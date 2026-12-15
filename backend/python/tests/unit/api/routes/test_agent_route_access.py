"""Who may read, change, share and delete an agent, driven through the real
routes in `app/api/routes/agent.py`.

Only the graph database and the config store are replaced (see
`tests/support/agent_routes.py`); routing, the scope check, body parsing and
every permission decision are the production code. The identity always comes
from the authenticated request, so each test also sends ids of its own in the
query string or body to prove they are ignored.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.agent_routes import (
    AGENTS,
    ORGS_COLL,
    PERMISSION,
    USERS_COLL,
    FakeConfigService,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)
from tests.support.edition import (
    org_wide_service_account_agents,  # noqa: F401 - fixture
)

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

NOT_FOUND = "Agent not found or you don't have access to it"


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    g.add_agent("private", "alice", description="alice only")
    g.add_agent("shared", "alice", share_with_org=True)
    g.add_apps("c1", "conn-1", "conn-2", "conn-owner-only")
    return g


# MCP server instances the attach tests use; `other-org` belongs to mallory's org. An
# attachment takes its name and type from these stored records, not from the request.
_MCP_INSTANCES = {
    f"/services/mcp/instances/{instance_id}": {"_id": instance_id, "orgId": org_id, "name": name, "typeId": name}
    for instance_id, org_id, name in (
        ("inst-9", "org-1", "github"), ("i1", "org-1", "github"), ("i2", "org-1", "linear"), ("other-org", "org-2", "github"),
    )
}


# The toolset instances they attach: org-1's `inst-1`, and a personal one of alice's.
_TOOLSET_INSTANCES = {
    "/services/toolset-instances": [{"_id": "inst-1", "orgId": "org-1", "instanceName": "Slack", "toolsetType": "slack"}],
    "/services/toolset-user-instances/org-1/u-alice/alice-slack": {
        "_id": "alice-slack", "orgId": "org-1", "createdBy": "u-alice", "scope": "personal",
        "instanceName": "My Slack", "toolsetType": "slack",
    },
}


@pytest.fixture
def client(graph: InMemoryGraph) -> TestClient:
    c, _ = make_client(graph, FakeConfigService({**_MCP_INSTANCES, **_TOOLSET_INSTANCES}))
    return c


def _org_edges(graph: InMemoryGraph, agent_key: str) -> list[dict]:
    return [e for e in graph.edges_to(PERMISSION, f"{AGENTS}/{agent_key}") if e.get("type") == "ORG"]


def _no_leak(response) -> None:
    text = response.text
    assert "10.0.0.7" not in text and "connection refused" not in text
    assert "Traceback" not in text


class TestAuthentication:
    def test_request_without_identity_is_rejected(self, client) -> None:
        response = client.get("/api/v1/agent/private")
        assert response.status_code == 401

    def test_identity_without_org_is_rejected(self, graph) -> None:
        c, _ = make_client(graph, extra_users={"orgless": {"userId": "u-alice"}})
        response = c.get("/api/v1/agent/private", headers=as_user("orgless"))
        assert response.status_code == 401
        assert "Authentication required" in response.json()["detail"]

    def test_oauth_token_without_an_agent_scope_is_rejected(self, graph) -> None:
        c, _ = make_client(graph, extra_users={"app": {
            "userId": "u-alice", "orgId": "org-1", "isOAuth": True, "oauthScopes": ["conversation:chat"],
        }})
        response = c.get("/api/v1/agent/private", headers=as_user("app"))
        assert response.status_code == 403
        assert "Insufficient scope" in response.json()["detail"]

    def test_oauth_token_with_agent_write_may_read_the_agent(self, graph) -> None:
        # A token allowed to change an agent may read it: updates and deletes read it first.
        c, _ = make_client(graph, extra_users={"app": {
            "userId": "u-alice", "orgId": "org-1", "isOAuth": True, "oauthScopes": ["agent:write"],
        }})
        response = c.get("/api/v1/agent/private", headers=as_user("app"))
        assert response.status_code == 200
        assert response.json()["agent"]["createdBy"] == "u-alice"


class TestReadAgent:
    def test_owner_reads_own_agent_with_edit_rights(self, client) -> None:
        response = client.get("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code == 200
        agent = response.json()["agent"]
        assert agent["can_edit"] is True and agent["can_delete"] is True
        # createdBy goes out as the creator's public userId, not the graph key.
        assert agent["createdBy"] == "u-alice"
        assert agent["usesOrgDefault"] is True

    @pytest.mark.parametrize("caller", ["bob", "mallory"])
    def test_unshared_agent_is_invisible_to_everyone_else(self, client, caller) -> None:
        response = client.get(
            "/api/v1/agent/private?userId=u-alice&orgId=org-1", headers=as_user(caller),
        )
        assert response.status_code == 404
        assert response.json()["detail"] == NOT_FOUND

    def test_org_shared_agent_is_read_only_for_a_colleague(self, client) -> None:
        response = client.get("/api/v1/agent/shared", headers=as_user("bob"))
        assert response.status_code == 200
        agent = response.json()["agent"]
        assert agent["access_type"] == "ORG"
        assert agent["can_edit"] is False and agent["can_delete"] is False

    def test_org_shared_agent_is_invisible_to_another_org(self, client, graph) -> None:
        response = client.get("/api/v1/agent/shared?orgId=org-1", headers=as_user("mallory"))
        assert response.status_code == 404
        # The permission check ran with mallory's own org, not the query string's.
        (args, _), = graph.calls_to("check_agent_permission")
        assert args == ("shared", user_key("mallory"), "org-2")

    def test_deleted_agent_reads_as_not_found(self, client, graph) -> None:
        graph.nodes[AGENTS]["private"]["isDeleted"] = True
        response = client.get("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code == 404

    def test_database_outage_is_not_reported_as_not_found(self, client, graph) -> None:
        graph.fail("check_agent_permission")
        response = client.get("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code != 404
        assert response.json()["detail"].startswith("We couldn't load this agent.")
        _no_leak(response)

    def test_user_lookup_outage_is_not_reported_as_not_found(self, client, graph) -> None:
        graph.fail("get_user_by_user_id")
        response = client.get("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code == 503
        assert response.json()["detail"] == DATABASE_UNREACHABLE
        assert response.headers["retry-after"] == "5"
        _no_leak(response)

    def test_models_are_enriched_from_the_model_catalogue(self, graph) -> None:
        from tests.support.agent_routes import FakeConfigService

        graph.nodes[AGENTS]["private"]["models"] = ["m1_gpt-x", "gone"]
        config = FakeConfigService({"/services/aiModels": {"llm": [
            {"modelKey": "m1", "provider": "openai", "isReasoning": True},
        ]}})
        c, _ = make_client(graph, config)
        agent = c.get("/api/v1/agent/private", headers=as_user("alice")).json()["agent"]
        assert agent["usesOrgDefault"] is False
        assert agent["models"][0] == {
            "modelKey": "m1", "modelName": "gpt-x", "provider": "openai", "isReasoning": True,
            "isMultimodal": False, "isDefault": False, "modelType": "llm", "modelFriendlyName": "gpt-x",
        }
        # A model removed from the catalogue is still listed, marked unknown.
        assert agent["models"][1]["provider"] == "unknown"


@pytest.mark.usefixtures("org_wide_service_account_agents")
class TestUpdateAgent:
    def test_owner_can_rename(self, client, graph) -> None:
        response = client.put(
            "/api/v1/agent/private", headers=as_user("alice"), json={"name": "Renamed"},
        )
        assert response.status_code == 200
        assert graph.nodes[AGENTS]["private"]["name"] == "Renamed"

    def test_colleague_with_read_access_cannot_edit(self, client, graph) -> None:
        response = client.put(
            "/api/v1/agent/shared", headers=as_user("bob"),
            json={"name": "Hijacked", "createdBy": user_key("bob")},
        )
        assert response.status_code == 403
        assert "only owner can edit" in response.json()["detail"]
        assert graph.nodes[AGENTS]["shared"]["name"] == "Agent shared"
        assert not graph.calls_to("update_agent")

    @pytest.mark.parametrize("caller,agent", [("bob", "private"), ("mallory", "private"), ("mallory", "shared")])
    def test_agent_outside_reach_reads_as_not_found(self, client, graph, caller, agent) -> None:
        response = client.put(f"/api/v1/agent/{agent}", headers=as_user(caller), json={"name": "x"})
        assert response.status_code == 404
        assert graph.nodes[AGENTS][agent]["name"] == f"Agent {agent}"

    def test_body_cannot_rewrite_ownership_fields(self, client, graph) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "name": "ok", "createdBy": user_key("mallory"), "orgId": "org-2", "isDeleted": True,
        })
        assert response.status_code == 200
        stored = graph.nodes[AGENTS]["private"]
        assert stored["createdBy"] == user_key("alice")
        assert stored["isDeleted"] is False
        assert "orgId" not in stored

    def test_reader_cannot_turn_org_sharing_off(self, client, graph) -> None:
        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={"shareWithOrg": False})
        assert response.status_code == 403
        assert len(_org_edges(graph, "shared")) == 1

    def test_owner_shares_with_their_own_org_only(self, client, graph) -> None:
        response = client.put(
            "/api/v1/agent/private", headers=as_user("alice"),
            json={"shareWithOrg": True, "orgId": "org-2"},
        )
        assert response.status_code == 200
        (edge,) = _org_edges(graph, "private")
        assert edge["_from"] == f"{ORGS_COLL}/org-1"
        assert edge["role"] == "READER"
        # Now visible to a colleague, still not to another org.
        assert client.get("/api/v1/agent/private", headers=as_user("bob")).status_code == 200
        assert client.get("/api/v1/agent/private", headers=as_user("mallory")).status_code == 404

    def test_owner_stops_sharing(self, client, graph) -> None:
        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json={"shareWithOrg": False})
        assert response.status_code == 200
        assert _org_edges(graph, "shared") == []
        assert client.get("/api/v1/agent/shared", headers=as_user("bob")).status_code == 404

    def test_sharing_flag_already_in_place_writes_nothing(self, client, graph) -> None:
        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json={"shareWithOrg": True})
        assert response.status_code == 200
        assert not graph.calls_to("batch_create_edges")
        assert len(_org_edges(graph, "shared")) == 1

    def test_service_account_agent_cannot_be_unshared(self, client, graph) -> None:
        graph.nodes[AGENTS]["shared"]["isServiceAccount"] = True
        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json={"shareWithOrg": False})
        assert response.status_code == 400
        assert "must always be shared" in response.json()["detail"]
        assert len(_org_edges(graph, "shared")) == 1

    def test_service_account_agent_cannot_become_a_regular_agent(self, client, graph) -> None:
        graph.nodes[AGENTS]["shared"]["isServiceAccount"] = True
        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json={"isServiceAccount": False})
        assert response.status_code == 400
        assert graph.nodes[AGENTS]["shared"]["isServiceAccount"] is True

    def test_becoming_a_service_account_forces_org_sharing(self, client, graph) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"isServiceAccount": True})
        assert response.status_code == 200
        assert len(_org_edges(graph, "private")) == 1
        assert graph.nodes[AGENTS]["private"]["isServiceAccount"] is True

    @pytest.mark.parametrize("body,fragment", [
        ({"models": [{"modelKey": "m1", "isReasoning": False}]}, "at least one reasoning model"),
        ({"defaultReasoningEffort": "extreme"}, "Invalid defaultReasoningEffort 'extreme'"),
    ])
    def test_invalid_input_is_rejected_before_anything_is_written(self, client, graph, body, fragment) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json=body)
        assert response.status_code == 400
        assert fragment in response.json()["detail"]
        assert not graph.calls_to("update_agent")
        assert not graph.calls_to("begin_transaction")

    def test_invalid_mcp_servers_leave_the_whole_edit_unsaved(self, client, graph) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "name": "Renamed",
            "mcpServers": [
                {"instanceId": "i1", "name": "a", "typeId": "github"},
                {"instanceId": "i2", "name": "b", "typeId": "github"},
            ],
        })
        assert response.status_code == 400
        assert "two MCP server instances of the same type" in response.json()["detail"]
        assert graph.nodes[AGENTS]["private"]["name"] == "Agent private"
        assert not graph.calls_to("update_agent")

    def test_empty_models_list_reverts_to_org_default(self, client, graph) -> None:
        graph.nodes[AGENTS]["private"]["models"] = ["m1"]
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"models": []})
        assert response.status_code == 200
        assert graph.nodes[AGENTS]["private"]["models"] == []

    def test_empty_body_is_rejected(self, client) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), content=b"")
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid request: Request body is required"

    @pytest.mark.parametrize("raw,fragment", [
        (b"{not json", "Invalid JSON. Check that the request body is valid JSON"),
        (b"\xff\xfe", "Invalid JSON. Check that the request body is valid JSON"),
        (b'["name"]', "must be a JSON object"),
    ])
    def test_unreadable_body_is_explained_without_parser_internals(self, client, graph, raw, fragment) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), content=raw)
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert fragment in detail
        assert "line 1 column" not in detail and "codec" not in detail
        assert not graph.calls_to("update_agent")

    def test_storage_refusing_the_update_is_a_server_error(self, client, graph) -> None:
        async def refuse(*_a: object, **_k: object) -> bool:
            return False
        graph.update_agent = refuse
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"name": "x"})
        assert response.status_code == 500

    def test_database_outage_is_not_reported_as_not_found(self, client, graph) -> None:
        graph.fail("check_agent_permission")
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"name": "x"})
        assert response.status_code != 404
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        _no_leak(response)


class TestUpdateAttachments:
    """Replacing toolsets, knowledge, MCP servers and skills on an agent."""

    def _seed_toolset(self, graph: InMemoryGraph) -> None:
        graph.add_node("agentToolsets", {"_key": "ts-old", "name": "jira"})
        graph.add_node("agentTools", {"_key": "tool-old", "name": "search", "fullName": "jira.search"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/private", "_to": "agentToolsets/ts-old"})
        graph.add_edge("toolsetHasTool", {"_from": "agentToolsets/ts-old", "_to": "agentTools/tool-old"})

    def test_toolsets_are_replaced(self, client, graph) -> None:
        self._seed_toolset(graph)
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [
            {"name": "Slack", "instanceId": "inst-1", "tools": [{"name": "send"}]},
        ]})
        assert response.status_code == 200
        assert "ts-old" not in graph.nodes["agentToolsets"]
        assert "tool-old" not in graph.nodes["agentTools"]
        (toolset,) = graph.nodes["agentToolsets"].values()
        assert toolset["name"] == "slack" and toolset["instanceId"] == "inst-1"
        (tool,) = graph.nodes["agentTools"].values()
        assert tool["fullName"] == "slack.send"

    def test_a_toolset_instance_that_doesnt_exist_is_refused(self, client, graph) -> None:
        self._seed_toolset(graph)
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [
            {"name": "Slack", "instanceId": "never-existed", "tools": [{"name": "send"}]},
        ]})
        assert response.status_code == 400
        assert "ts-old" in graph.nodes["agentToolsets"]

    def test_a_personal_toolset_stays_off_an_agent_shared_with_the_org(self, client, graph) -> None:
        personal = {"name": "Slack", "instanceId": "alice-slack", "tools": [{"name": "send"}]}
        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json={"toolsets": [personal]})
        assert response.status_code == 400
        assert "Personal actions" in response.json()["detail"]
        assert client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [personal]}).status_code == 200

    def test_replacing_with_several_toolsets_files_each_tool_correctly(self, client, graph) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [
            {"name": "jira", "tools": [{"name": "search"}]},
            {"name": "slack", "tools": [{"name": "send"}]},
        ]})
        assert response.status_code == 200
        stored = {t["fullName"]: t["toolsetName"] for t in graph.nodes["agentTools"].values()}
        assert stored == {"jira.search": "jira", "slack.send": "slack"}

    def test_failed_toolset_removal_is_rolled_back(self, client, graph) -> None:
        self._seed_toolset(graph)
        graph.fail("delete_nodes")
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": []})
        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        assert graph.rolled_back
        _no_leak(response)

    _SLACK = {"name": "Slack", "instanceId": "inst-1", "tools": [{"name": "send"}]}

    def _linked_toolsets(self, graph: InMemoryGraph) -> list[str]:
        return [e["_to"] for e in graph.edges_from("agentHasToolset", f"{AGENTS}/private")]

    def _assert_old_toolset_intact(self, graph: InMemoryGraph) -> None:
        assert self._linked_toolsets(graph) == ["agentToolsets/ts-old"]
        assert set(graph.nodes["agentToolsets"]) == {"ts-old"}
        assert set(graph.nodes["agentTools"]) == {"tool-old"}
        assert [e["_to"] for e in graph.edges_from("toolsetHasTool", "agentToolsets/ts-old")] == [
            "agentTools/tool-old",
        ]

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    @pytest.mark.parametrize("failing,collection", [
        ("batch_upsert_nodes", "agentToolsets"),
        ("batch_upsert_nodes", "agentTools"),
        ("batch_create_edges", "toolsetHasTool"),
        ("batch_create_edges", "agentHasToolset"),
    ])
    @pytest.mark.parametrize("how", ["raises", "returns_false"])
    def test_failed_toolset_save_keeps_the_old_toolsets(
        self, client, graph, failing, collection, how, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_toolset(graph)
        real = getattr(graph, failing)

        async def fail_for(items: list[dict], target: str, transaction: str | None = None) -> bool:
            if target == collection:
                if how == "raises":
                    raise RuntimeError("write timed out on 10.0.0.7")
                return False
            return await real(items, target, transaction)
        setattr(graph, failing, fail_for)

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [self._SLACK]})

        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        _no_leak(response)
        self._assert_old_toolset_intact(graph)

    def test_new_toolsets_are_written_in_the_saves_transaction(self, client, graph) -> None:
        self._seed_toolset(graph)
        seen: list[str | None] = []
        for name in ("batch_upsert_nodes", "batch_create_edges"):
            real = getattr(graph, name)

            async def record(items: list[dict], target: str, transaction: str | None = None, real=real) -> bool:
                if target in ("agentToolsets", "agentTools", "toolsetHasTool", "agentHasToolset"):
                    seen.append(transaction)
                return await real(items, target, transaction)
            setattr(graph, name, record)

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [self._SLACK]})

        assert response.status_code == 200
        assert len(seen) == 4
        (transaction,) = set(seen)
        assert transaction in graph.committed

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failure_between_old_unlinks_finishes_on_the_new_toolsets(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_toolset(graph)
        graph.add_node("agentToolsets", {"_key": "ts-old2", "name": "github"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/private", "_to": "agentToolsets/ts-old2"})
        real = graph.delete_all_edges_for_node
        failed: list[str] = []

        async def fail_second_once(node_key: str, collection: str, transaction: str | None = None) -> int:
            if node_key == "agentToolsets/ts-old2" and collection == "agentHasToolset" and not failed:
                failed.append(node_key)
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(node_key, collection, transaction)
        graph.delete_all_edges_for_node = fail_second_once

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [self._SLACK]})

        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        if rollback_undoes_writes:
            assert sorted(self._linked_toolsets(graph)) == ["agentToolsets/ts-old", "agentToolsets/ts-old2"]
            assert set(graph.nodes["agentToolsets"]) == {"ts-old", "ts-old2"}
        else:
            # Writes that can't be undone: the old links were going anyway, so the save finishes.
            (new_toolset,) = self._linked_toolsets(graph)
            new_key = new_toolset.split("/", 1)[1]
            assert graph.nodes["agentToolsets"][new_key]["name"] == "slack"
            assert set(graph.nodes["agentToolsets"]) == {new_key}
            (tool,) = graph.nodes["agentTools"].values()
            assert tool["fullName"] == "slack.send"

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failure_removing_old_nodes_keeps_the_new_toolsets_linked(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_toolset(graph)
        real = graph.delete_nodes
        failed: list[str] = []

        async def fail_old_tools_once(keys: list[str], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentTools" and "tool-old" in keys and not failed:
                failed.append(collection)
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(keys, collection, transaction)
        graph.delete_nodes = fail_old_tools_once

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": [self._SLACK]})

        assert response.status_code == 500
        if rollback_undoes_writes:
            self._assert_old_toolset_intact(graph)
        else:
            (new_toolset,) = self._linked_toolsets(graph)
            assert new_toolset != "agentToolsets/ts-old"
            assert "ts-old" not in graph.nodes["agentToolsets"]
            assert "tool-old" not in graph.nodes["agentTools"]

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failed_removal_of_every_toolset_keeps_them(self, client, graph, rollback_undoes_writes) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_toolset(graph)
        graph.fail("delete_all_edges_for_node")

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": []})

        assert response.status_code == 500
        self._assert_old_toolset_intact(graph)

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_removing_every_toolset_still_cleans_up_when_old_nodes_fail_to_delete(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_toolset(graph)
        real = graph.delete_nodes
        failed: list[str] = []

        async def fail_old_tools_once(keys: list[str], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentTools" and not failed:
                failed.append(collection)
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(keys, collection, transaction)
        graph.delete_nodes = fail_old_tools_once

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"toolsets": []})

        assert response.status_code == 500
        if rollback_undoes_writes:
            self._assert_old_toolset_intact(graph)
        else:
            # Every old link is already gone, as asked; the records they pointed to go too.
            assert self._linked_toolsets(graph) == []
            assert graph.nodes["agentToolsets"] == {}
            assert graph.nodes["agentTools"] == {}

    def test_mcp_servers_are_replaced(self, client, graph) -> None:
        graph.add_node("agentMcpServers", {"_key": "mcp-old", "instanceId": "old"})
        graph.add_node("agentTools", {"_key": "mcp-tool-old", "name": "t"})
        graph.add_edge("agentHasMcpServer", {"_from": f"{AGENTS}/private", "_to": "agentMcpServers/mcp-old"})
        graph.add_edge("mcpServerHasTool", {"_from": "agentMcpServers/mcp-old", "_to": "agentTools/mcp-tool-old"})
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"mcpServers": [
            {"instanceId": "inst-9", "name": "github", "typeId": "github", "tools": [{"name": "list_issues"}]},
        ]})
        assert response.status_code == 200
        assert "mcp-old" not in graph.nodes["agentMcpServers"]
        (server,) = graph.nodes["agentMcpServers"].values()
        assert server["instanceId"] == "inst-9" and server["typeId"] == "github"
        assert server["userId"] == "u-alice"
        (tool,) = graph.nodes["agentTools"].values()
        assert tool["fullName"] == "mcp_github_list_issues"
        # The agent document is one transaction; removing the old servers and attaching the new ones is the other.
        assert len(graph.committed) == 2

    @pytest.mark.parametrize("instance_id", ["never-existed", "other-org"])
    def test_attaching_an_mcp_server_outside_the_org_is_rejected_before_any_write(
        self, client, graph, instance_id,
    ) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"mcpServers": [
            {"instanceId": instance_id, "name": "github", "displayName": "GitHub", "tools": [{"name": "t"}]},
        ]})
        assert response.status_code == 400
        assert "MCP server(s) not found: GitHub" in response.json()["detail"]
        assert not graph.calls_to("update_agent")
        assert graph.committed == []

    def test_detaching_every_mcp_server(self, client, graph) -> None:
        graph.add_node("agentMcpServers", {"_key": "mcp-old", "instanceId": "old"})
        graph.add_edge("agentHasMcpServer", {"_from": f"{AGENTS}/private", "_to": "agentMcpServers/mcp-old"})
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"mcpServers": []})
        assert response.status_code == 200
        assert graph.nodes["agentMcpServers"] == {}

    def test_failed_mcp_attach_is_rolled_back(self, client, graph) -> None:
        async def flaky(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == "mcpServerHasTool":
                raise RuntimeError("edge write failed")
            return await InMemoryGraph.batch_create_edges(graph, edges, collection, transaction)
        graph.batch_create_edges = flaky
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"mcpServers": [
            {"instanceId": "inst-9", "name": "github", "tools": [{"name": "list_issues"}]},
        ]})
        assert response.status_code == 500
        assert graph.rolled_back
        _no_leak(response)

    def test_knowledge_is_replaced(self, client, graph) -> None:
        graph.add_node("agentKnowledge", {"_key": "kn-old", "connectorId": "old"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/kn-old"})
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"knowledge": [
            {"connectorId": "conn-1", "filters": '{"recordGroups": ["g1"]}'},
            {"connectorId": "  "},
        ]})
        assert response.status_code == 200
        (node,) = graph.nodes["agentKnowledge"].values()
        assert node["connectorId"] == "conn-1"
        assert json.loads(node["filters"]) == {"recordGroups": ["g1"]}

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    @pytest.mark.parametrize("failing", ["batch_upsert_nodes", "batch_create_edges"])
    @pytest.mark.parametrize("how", ["raises", "returns_false"])
    def test_failed_knowledge_save_keeps_the_old_knowledge(
        self, client, graph, failing, how, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        graph.add_node("agentKnowledge", {"_key": "kn-old", "connectorId": "old"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/kn-old"})
        real = getattr(graph, failing)

        async def fail_for_knowledge(items: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection in ("agentKnowledge", "agentHasKnowledge"):
                if how == "raises":
                    raise RuntimeError("write timed out on 10.0.0.7")
                return False
            return await real(items, collection, transaction)
        setattr(graph, failing, fail_for_knowledge)
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": [{"connectorId": "conn-1"}],
        })
        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        _no_leak(response)
        assert graph.rolled_back
        assert set(graph.nodes["agentKnowledge"]) == {"kn-old"}
        assert [e["_to"] for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/private")] == [
            "agentKnowledge/kn-old",
        ]

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failed_removal_of_old_knowledge_leaves_exactly_the_old_knowledge(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        graph.add_node("agentKnowledge", {"_key": "kn-old", "connectorId": "old"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/kn-old"})
        real = graph.delete_all_edges_for_node

        async def fail_on_old(node_key: str, collection: str, transaction: str | None = None) -> int:
            if node_key == "agentKnowledge/kn-old":
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(node_key, collection, transaction)
        graph.delete_all_edges_for_node = fail_on_old
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": [{"connectorId": "conn-1"}],
        })
        assert response.status_code == 500
        _no_leak(response)
        assert set(graph.nodes["agentKnowledge"]) == {"kn-old"}
        assert [e["_to"] for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/private")] == [
            "agentKnowledge/kn-old",
        ]

    def _seed_two_old(self, graph: InMemoryGraph) -> None:
        for key in ("kn-old", "kn-old2"):
            graph.add_node("agentKnowledge", {"_key": key, "connectorId": key})
            graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": f"agentKnowledge/{key}"})

    def _linked(self, graph: InMemoryGraph) -> set[str]:
        return {e["_to"] for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/private")}

    def _new_ids(self, graph: InMemoryGraph) -> set[str]:
        return {f"agentKnowledge/{k}" for k in graph.nodes["agentKnowledge"] if not k.startswith("kn-old")}

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failure_removing_old_nodes_after_their_links_keeps_the_new_set(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        # Auto-commit Neo4j: the old links are already gone, so the new set is all the agent has.
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_two_old(graph)
        real = graph.delete_nodes

        async def fail_on_old_nodes(keys: list[str], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentKnowledge" and "kn-old" in keys:
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(keys, collection, transaction)
        graph.delete_nodes = fail_on_old_nodes
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": [{"connectorId": "conn-1"}],
        })
        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        if rollback_undoes_writes:
            assert self._linked(graph) == {"agentKnowledge/kn-old", "agentKnowledge/kn-old2"}
        else:
            new_ids = self._new_ids(graph)
            assert len(new_ids) == 1
            assert self._linked(graph) == new_ids

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_failure_between_old_link_removals_finishes_on_the_new_set(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_two_old(graph)
        real = graph.delete_all_edges_for_node
        failed: list[str] = []

        async def fail_second_once(node_key: str, collection: str, transaction: str | None = None) -> int:
            if node_key == "agentKnowledge/kn-old2" and not failed:
                failed.append(node_key)
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(node_key, collection, transaction)
        graph.delete_all_edges_for_node = fail_second_once
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": [{"connectorId": "conn-1"}],
        })
        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't save this agent.")
        if rollback_undoes_writes:
            assert self._linked(graph) == {"agentKnowledge/kn-old", "agentKnowledge/kn-old2"}
            assert self._new_ids(graph) == set()
        else:
            new_ids = self._new_ids(graph)
            assert len(new_ids) == 1
            assert self._linked(graph) == new_ids

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_new_knowledge_that_could_not_be_linked_is_not_left_behind(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        real = graph.batch_create_edges

        async def fail_links(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentHasKnowledge":
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(edges, collection, transaction)
        graph.batch_create_edges = fail_links
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": [{"connectorId": "conn-1"}, {"connectorId": "conn-2"}],
        })
        assert response.status_code == 500
        assert graph.nodes.get("agentKnowledge", {}) == {}
        assert graph.edges_from("agentHasKnowledge", f"{AGENTS}/private") == []

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    def test_removing_all_knowledge_still_cleans_up_when_old_nodes_fail_to_delete(
        self, client, graph, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        self._seed_two_old(graph)
        real = graph.delete_nodes
        failed: list[str] = []

        async def fail_old_knowledge_once(keys: list[str], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentKnowledge" and not failed:
                failed.append(collection)
                raise RuntimeError("write timed out on 10.0.0.7")
            return await real(keys, collection, transaction)
        graph.delete_nodes = fail_old_knowledge_once

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"knowledge": []})

        assert response.status_code == 500
        if rollback_undoes_writes:
            assert self._linked(graph) == {"agentKnowledge/kn-old", "agentKnowledge/kn-old2"}
        else:
            assert self._linked(graph) == set()
            assert graph.nodes["agentKnowledge"] == {}

    def test_skills_link_only_to_the_callers_own_or_builtin_active_skills(self, client, graph) -> None:
        skills = [
            {"_key": "org-1_mine", "orgId": "org-1", "createdBy": user_key("alice")},
            {"_key": "org-1_builtin", "orgId": "org-1", "source": "builtin", "createdBy": "system:builtin-seeder"},
            {"_key": "org-1_bobs", "orgId": "org-1", "createdBy": user_key("bob")},
            {"_key": "org-1_old", "orgId": "org-1", "createdBy": user_key("alice"), "status": "deprecated"},
        ]
        for s in skills:
            graph.add_node("agentSkills", s)
        # Another org's skill stored under a key that looks like ours.
        graph.add_node("agentSkills", {"_key": "org-1_foreign", "orgId": "org-2", "source": "builtin", "createdBy": "system:builtin-seeder"})
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "skills": [{"name": "mine"}, "builtin", "bobs", "old", "foreign", "missing", "mine", 7],
        })
        assert response.status_code == 200
        linked = [e["skillName"] for e in graph.edges_from("agentHasSkill", f"{AGENTS}/private")]
        assert linked == ["mine", "builtin"]


class TestDeleteAgent:
    def test_owner_deletes_and_agent_disappears(self, client, graph) -> None:
        response = client.delete("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code == 200
        assert response.json()["deleted"]["agents"] == 1
        assert graph.nodes[AGENTS]["private"]["isDeleted"] is True
        assert graph.committed
        assert client.get("/api/v1/agent/private", headers=as_user("alice")).status_code == 404

    def test_colleague_with_read_access_cannot_delete(self, client, graph) -> None:
        response = client.delete("/api/v1/agent/shared", headers=as_user("bob"))
        assert response.status_code == 403
        assert graph.nodes[AGENTS]["shared"]["isDeleted"] is False
        assert not graph.calls_to("begin_transaction")

    @pytest.mark.parametrize("caller,agent", [("bob", "private"), ("mallory", "shared")])
    def test_agent_outside_reach_reads_as_not_found(self, client, graph, caller, agent) -> None:
        response = client.delete(f"/api/v1/agent/{agent}", headers=as_user(caller))
        assert response.status_code == 404
        assert graph.nodes[AGENTS][agent]["isDeleted"] is False

    def test_failed_delete_is_rolled_back(self, client, graph) -> None:
        async def refuse(*_a: object, **_k: object) -> bool:
            return False
        graph.delete_agent = refuse
        response = client.delete("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code == 500
        assert graph.rolled_back and not graph.committed

    def test_outage_mid_delete_is_rolled_back_without_leaking(self, client, graph) -> None:
        graph.fail("delete_agent")
        response = client.delete("/api/v1/agent/private", headers=as_user("alice"))
        assert response.status_code != 404
        assert response.json()["detail"].startswith("We couldn't delete this agent.")
        assert graph.rolled_back
        _no_leak(response)

    def test_service_account_delete_stops_only_its_own_token_refreshes(self, client, graph, monkeypatch) -> None:
        from tests.support.agent_routes import FakeConfigService

        graph.nodes[AGENTS]["shared"]["isServiceAccount"] = True
        config = FakeConfigService({
            "/services/toolsets/inst-1/shared": {}, "/services/toolsets/inst-1/other-agent": {},
        })
        cancelled: list[str] = []

        class _Refresh:
            def cancel_refresh_task(self, key: str) -> None:
                cancelled.append(key)

        from app.connectors.core.base.token_service import (
            startup_service as startup_module,
        )
        monkeypatch.setattr(
            startup_module.startup_service, "get_toolset_token_refresh_service", lambda: _Refresh(),
        )
        c, _ = make_client(graph, config)
        response = c.delete("/api/v1/agent/shared", headers=as_user("alice"))
        assert response.status_code == 200
        assert cancelled == ["/services/toolsets/inst-1/shared"]


class TestListAgents:
    @pytest.fixture
    def many(self) -> InMemoryGraph:
        g = InMemoryGraph()
        for i in range(45):
            g.add_agent(f"a{i:02d}", "alice")
        g.add_agent("bobs", "bob")
        return g

    @pytest.mark.parametrize("page,has_next,has_prev,count", [
        (1, True, False, 20), (2, True, True, 20), (3, False, True, 5), (4, False, True, 0),
    ])
    def test_pagination_envelope(self, many, page, has_next, has_prev, count) -> None:
        c, _ = make_client(many)
        body = c.get(f"/api/v1/agent/?page={page}&limit=20", headers=as_user("alice")).json()
        assert body["pagination"] == {
            "currentPage": page, "limit": 20, "totalItems": 45, "totalPages": 3,
            "hasNext": has_next, "hasPrev": has_prev,
        }
        assert len(body["agents"]) == count
        assert all(a["createdBy"] == "u-alice" for a in body["agents"])

    def test_listing_uses_the_callers_identity_not_query_ids(self, many) -> None:
        c, _ = make_client(many)
        body = c.get("/api/v1/agent/?limit=200&userId=u-bob&orgId=org-2", headers=as_user("alice")).json()
        assert "bobs" not in {a["_key"] for a in body["agents"]}
        (args, kwargs), = many.calls_to("get_all_agents")
        assert args == (user_key("alice"), "org-1")

    def test_deleted_agents_listed_only_on_request(self, many) -> None:
        many.nodes[AGENTS]["a00"]["isDeleted"] = True
        c, _ = make_client(many)
        live = c.get("/api/v1/agent/?limit=200", headers=as_user("alice")).json()
        deleted = c.get("/api/v1/agent/?limit=200&isDeleted=true", headers=as_user("alice")).json()
        assert "a00" not in {a["_key"] for a in live["agents"]}
        assert [a["_key"] for a in deleted["agents"]] == ["a00"]

    @pytest.mark.parametrize("query", ["page=0", "limit=0", "limit=201", "sort_order=sideways"])
    def test_invalid_pagination_is_rejected(self, many, query) -> None:
        c, _ = make_client(many)
        assert c.get(f"/api/v1/agent/?{query}", headers=as_user("alice")).status_code == 422

    def test_plain_list_from_provider_is_still_paginated(self, graph) -> None:
        async def as_list(*_a: object, **_k: object) -> list:
            return [{"_key": "x", "createdBy": "system", "models": ["m"]}, "not-a-dict"]
        graph.get_all_agents = as_list
        c, _ = make_client(graph)
        body = c.get("/api/v1/agent/", headers=as_user("alice")).json()
        assert body["pagination"]["totalItems"] == 2
        assert body["agents"][0]["createdBy"] == "system"
        assert body["agents"][0]["usesOrgDefault"] is False

    def test_outage_is_reported_in_plain_words(self, client, graph) -> None:
        graph.fail("get_all_agents")
        response = client.get("/api/v1/agent/", headers=as_user("alice"))
        assert response.json()["detail"].startswith("We couldn't load your agents.")
        _no_leak(response)


class TestUsageLookups:
    """The pre-delete lookups list every agent in the org, private ones included, so only admins may call them."""

    @pytest.fixture(autouse=True)
    def _admin(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        asked: list[str] = []

        async def is_admin(user_id, org_id, request, config_service) -> bool:
            asked.append(user_id)
            return self.caller_is_admin

        self.caller_is_admin = True
        monkeypatch.setattr("app.edition_config.check_user_is_admin", is_admin)
        return asked

    @pytest.mark.parametrize("path", ["/api/v1/agent/model-usage/m1", "/api/v1/agent/web-search-usage/serper"])
    def test_a_member_cannot_list_the_orgs_agents(self, graph, path) -> None:
        graph.nodes[AGENTS]["private"]["models"] = ["m1"]
        graph.nodes[AGENTS]["private"]["webSearch"] = "serper"
        self.caller_is_admin = False
        c, _ = make_client(graph)
        response = c.get(path, headers=as_user("bob"))
        assert response.status_code == 403
        assert "private" not in response.text and "alice" not in response.text
        assert not graph.calls_to("get_agents_by_model_key")
        assert not graph.calls_to("get_agents_by_web_search_provider")

    def test_the_role_is_checked_for_the_caller_not_an_id_in_the_request(self, graph, _admin) -> None:
        c, _ = make_client(graph)
        c.get("/api/v1/agent/model-usage/m1?userId=u-mallory", headers=as_user("alice"))
        assert _admin == ["u-alice"]

    def test_model_usage_is_scoped_to_the_callers_org(self, graph) -> None:
        graph.nodes[AGENTS]["private"]["models"] = ["m1"]
        graph.add_agent("theirs", "mallory", models=["m1"])
        c, _ = make_client(graph)
        body = c.get("/api/v1/agent/model-usage/m1?orgId=org-2", headers=as_user("alice")).json()
        assert [a["_key"] for a in body["agents"]] == ["private"]

    def test_blank_model_key_matches_nothing(self, client, graph) -> None:
        body = client.get("/api/v1/agent/model-usage/%20", headers=as_user("alice")).json()
        assert body == {"success": True, "agents": []}
        assert not graph.calls_to("get_agents_by_model_key")

    def test_model_usage_outage_is_a_server_error(self, client, graph) -> None:
        # Callers use this before deleting a model; an outage must not read as "unused".
        graph.fail("get_agents_by_model_key")
        response = client.get("/api/v1/agent/model-usage/m1", headers=as_user("alice"))
        assert response.status_code == 500
        _no_leak(response)

    def test_web_search_usage(self, graph) -> None:
        graph.nodes[AGENTS]["private"]["webSearch"] = "serper"
        c, _ = make_client(graph)
        body = c.get("/api/v1/agent/web-search-usage/SERPER", headers=as_user("alice")).json()
        assert [a["_key"] for a in body["agents"]] == ["private"]
        assert c.get("/api/v1/agent/web-search-usage/bing", headers=as_user("alice")).json()["agents"] == []


@pytest.mark.usefixtures("org_wide_service_account_agents")
class TestCreateAgent:
    def test_creator_and_org_come_from_the_caller(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "  Helper  ", "shareWithOrg": True,
            "createdBy": user_key("mallory"), "orgId": "org-2", "userId": "u-mallory",
        })
        assert response.status_code == 200
        agent = response.json()["agent"]
        assert agent["name"] == "Helper"
        assert agent["createdBy"] == "u-alice"
        stored = graph.nodes[AGENTS][agent["_key"]]
        assert stored["createdBy"] == user_key("alice")
        edges = graph.edges_to(PERMISSION, f"{AGENTS}/{agent['_key']}")
        assert {(e["_from"], e["role"]) for e in edges} == {
            (f"{USERS_COLL}/{user_key('alice')}", "OWNER"), (f"{ORGS_COLL}/org-1", "READER"),
        }
        assert graph.committed

    def test_service_account_agent_is_always_shared(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Bot", "isServiceAccount": True, "shareWithOrg": False,
        })
        key = response.json()["agent"]["_key"]
        assert len(_org_edges(graph, key)) == 1

    def test_unshared_by_default(self, client, graph) -> None:
        key = client.post("/api/v1/agent/create", headers=as_user("alice"), json={"name": "Solo"}).json()["agent"]["_key"]
        assert _org_edges(graph, key) == []
        assert client.get(f"/api/v1/agent/{key}", headers=as_user("bob")).status_code == 404

    @pytest.mark.parametrize("body,fragment", [
        ({"description": "no name"}, "'name' is required"),
        ({"name": "   "}, "'name' is required"),
        ({"name": "x", "models": [{"modelKey": "m1"}]}, "at least one reasoning model"),
        ({"name": "x", "defaultReasoningEffort": "turbo"}, "Invalid defaultReasoningEffort"),
    ])
    def test_invalid_input_is_rejected_before_anything_is_written(self, client, graph, body, fragment) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json=body)
        assert response.status_code == 400
        assert fragment in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")

    def test_full_payload_creates_every_attachment_in_one_transaction(self, client, graph) -> None:
        graph.add_node("agentSkills", {"_key": "org-1_mine", "orgId": "org-1", "createdBy": user_key("alice")})
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Full",
            "models": [{"modelKey": "m1", "modelName": "gpt-x", "isReasoning": True}, "m2"],
            "defaultReasoningEffort": "high",
            "webSearch": {"provider": "Tavily", "providerLabel": "Tavily"},
            "toolsets": [{"name": "jira", "tools": [{"name": "search"}]}, "junk", {"name": ""}],
            "mcpServers": [{"instanceId": "i1", "name": "github", "tools": [{"name": "t"}]}],
            "knowledge": [{"connectorId": "c1", "filters": "{}"}],
            "skills": ["mine"],
        })
        assert response.status_code == 200
        agent = response.json()["agent"]
        assert agent["models"] == ["m1_gpt-x", "m2"]
        assert agent["webSearch"] == {"provider": "tavily"}
        assert [t["name"] for t in agent["toolsets"]] == ["jira"]
        assert [m["name"] for m in agent["mcpServers"]] == ["github"]
        assert agent["knowledge"][0]["filters"] == {}
        assert agent["skills"] == [{"name": "mine"}]
        # The agent's own transaction, then one per MCP server.
        assert len(graph.calls_to("begin_transaction")) == 2
        assert len(graph.committed) == 2
        assert response.json()["status"] == "success"
        assert response.json()["warnings"] is None

    def test_creating_with_an_unknown_mcp_server_writes_nothing(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Bad", "mcpServers": [{"instanceId": "never-existed", "name": "github", "tools": []}],
        })
        assert response.status_code == 400
        assert not graph.calls_to("begin_transaction")

    @pytest.mark.parametrize("filters", ["not json", {"records": "x"}, {"records": [123]}, [1, 2]])
    def test_a_knowledge_limit_that_cannot_be_read_is_refused_before_anything_is_written(
        self, client, graph, filters,
    ) -> None:
        """Saved as "no filters" it would let the agent search the whole source."""
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Limited", "knowledge": [{"connectorId": "c1", "filters": filters}],
        })
        assert response.status_code == 400
        assert "cannot be read" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")

    def test_each_tool_is_filed_under_its_own_toolset(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Two toolsets",
            "toolsets": [
                {"name": "jira", "tools": [{"name": "search"}]},
                {"name": "slack", "tools": [{"name": "send"}]},
            ],
        })
        assert response.status_code == 200
        assert [(t["name"], [x["fullName"] for x in t["tools"]]) for t in response.json()["agent"]["toolsets"]] == [
            ("jira", ["jira.search"]), ("slack", ["slack.send"]),
        ]
        stored = {t["fullName"]: t["toolsetName"] for t in graph.nodes["agentTools"].values()}
        assert stored == {"jira.search": "jira", "slack.send": "slack"}

    def test_failure_mid_create_rolls_everything_back(self, client, graph) -> None:
        async def flaky(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentHasKnowledge":
                raise RuntimeError("write conflict on agentHasKnowledge/123")
            return await InMemoryGraph.batch_create_edges(graph, edges, collection, transaction)
        graph.batch_create_edges = flaky
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "x", "knowledge": [{"connectorId": "c1"}],
        })
        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't create this agent.")
        assert "write conflict" not in response.text
        assert graph.rolled_back and not graph.committed

    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    def test_failure_mid_create_on_neo4j_auto_commit_leaves_no_agent(self, client, graph, honours_explicit) -> None:
        graph.rollback_undoes_writes = False
        graph.honours_explicit = honours_explicit
        before = set(graph.nodes[AGENTS])
        graph.fail("batch_create_edges", RuntimeError("connection reset"))

        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={"name": "x"})

        assert response.status_code == 500
        assert graph.explicit_requests == [True]
        # With the kill switch off, today's auto-commit keeps the agent node without its owner.
        assert len(set(graph.nodes[AGENTS]) - before) == (0 if honours_explicit else 1)


    _TWO_MCP_SERVERS = [
        {"instanceId": "i1", "name": "github", "displayName": "GitHub", "tools": [{"name": "issues"}]},
        {"instanceId": "i2", "name": "linear", "tools": [{"name": "search"}]},
    ]

    def _attached_mcp_servers(self, graph: InMemoryGraph, agent_key: str) -> list[str]:
        return sorted(
            graph.nodes["agentMcpServers"][e["_to"].split("/", 1)[1]]["instanceId"]
            for e in graph.edges_from("agentHasMcpServer", f"{AGENTS}/{agent_key}")
        )

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    @pytest.mark.parametrize("how", ["raises", "returns_false"])
    def test_a_failed_mcp_server_leaves_the_agent_created_with_a_warning(
        self, client, graph, how, honours_explicit, rollback_undoes_writes,
    ) -> None:
        graph.rollback_undoes_writes = rollback_undoes_writes
        graph.honours_explicit = rollback_undoes_writes  # auto-commit even when a real transaction is asked for (NEO4J_CREATE_TRANSACTIONS=false)
        graph.honours_explicit = honours_explicit
        real = graph.batch_upsert_nodes

        async def refuse_github(nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == "agentMcpServers" and nodes[0]["instanceId"] == "i1":
                if how == "raises":
                    raise RuntimeError("connection reset by 10.0.0.7")
                return False
            return await real(nodes, collection, transaction)
        graph.batch_upsert_nodes = refuse_github

        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helper", "knowledge": [{"connectorId": "c1"}], "mcpServers": self._TWO_MCP_SERVERS,
        })

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "partial_success"
        assert body["message"] == "Agent created with warnings: 1 attachment(s) failed"
        (warning,) = body["warnings"]
        assert set(warning) == {"name", "error"}
        assert warning["name"] == "github"
        assert warning["error"].startswith("We couldn't add GitHub to the agent.")
        _no_leak(response)
        agent = body["agent"]
        assert [m["name"] for m in agent["mcpServers"]] == ["linear"]
        assert agent["knowledge"][0]["connectorId"] == "c1"
        assert agent["_key"] in graph.nodes[AGENTS]
        assert graph.edges_from("agentHasKnowledge", f"{AGENTS}/{agent['_key']}")
        assert self._attached_mcp_servers(graph, agent["_key"]) == ["i2"]
        assert graph.explicit_requests == [True, True, True]

    def _refuse_github_write(self, graph: InMemoryGraph, collection: str, how: str) -> None:
        """Fail github's write to *collection* (raising, or answering False)."""
        is_node_write = collection in ("agentMcpServers", "agentTools")
        method = "batch_upsert_nodes" if is_node_write else "batch_create_edges"
        real = getattr(graph, method)

        def is_github(items: list[dict]) -> bool:
            if collection == "agentMcpServers":
                return items[0]["instanceId"] == "i1"
            if collection == "agentTools":
                return items[0]["toolsetName"] == "github"
            server_key = items[0]["_to" if collection == "agentHasMcpServer" else "_from"].split("/", 1)[1]
            return graph.nodes["agentMcpServers"][server_key]["instanceId"] == "i1"

        async def refuse(items: list[dict], target: str, transaction: str | None = None) -> bool:
            if target == collection and is_github(items):
                if how == "raises":
                    raise RuntimeError(f"write conflict on {collection}/1")
                return False
            return await real(items, target, transaction)
        setattr(graph, method, refuse)

    _MCP_WRITES = ["agentMcpServers", "agentHasMcpServer", "agentTools", "mcpServerHasTool"]

    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    @pytest.mark.parametrize("how", ["raises", "returns_false"])
    @pytest.mark.parametrize("collection", _MCP_WRITES)
    def test_a_failed_mcp_server_is_not_left_attached(self, client, graph, collection, how, honours_explicit) -> None:
        graph.rollback_undoes_writes = False
        graph.honours_explicit = honours_explicit
        self._refuse_github_write(graph, collection, how)

        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helper", "mcpServers": self._TWO_MCP_SERVERS,
        })

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "partial_success"
        (warning,) = body["warnings"]
        assert warning["name"] == "github"
        assert warning["error"].startswith("We couldn't add GitHub to the agent.")
        key = body["agent"]["_key"]
        fetched = client.get(f"/api/v1/agent/{key}", headers=as_user("alice")).json()["agent"]
        assert [m["name"] for m in fetched["mcpServers"]] == [m["name"] for m in body["agent"]["mcpServers"]] == ["linear"]
        assert self._attached_mcp_servers(graph, key) == ["i2"]
        if collection != "agentHasMcpServer":
            assert sorted(m["instanceId"] for m in graph.nodes["agentMcpServers"].values()) == ["i2"]

    @pytest.mark.parametrize("failing", ["get_edges_from_node_with_target_name", "delete_all_edges_for_node"])
    def test_a_partly_attached_mcp_server_that_cannot_be_removed_is_reported_as_such(
        self, client, graph, failing,
    ) -> None:
        graph.rollback_undoes_writes = False
        graph.honours_explicit = False
        # The agent is linked last, so only a link that landed and then reported a failure
        # leaves a server partly attached.
        real = graph.batch_create_edges

        async def link_then_fail(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            result = await real(edges, collection, transaction)
            server_key = edges[0]["_to"].split("/", 1)[1]
            if collection == "agentHasMcpServer" and graph.nodes["agentMcpServers"][server_key]["instanceId"] == "i1":
                raise RuntimeError("connection reset after the write")
            return result
        graph.batch_create_edges = link_then_fail
        graph.fail(failing)

        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helper", "mcpServers": self._TWO_MCP_SERVERS,
        })

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "partial_success"
        (warning,) = body["warnings"]
        assert warning["name"] == "github"
        assert "may be partly attached" in warning["error"]
        assert "remove GitHub and add it again" in warning["error"]
        _no_leak(response)
        assert self._attached_mcp_servers(graph, body["agent"]["_key"]) == ["i1", "i2"]

    def test_mcp_servers_are_not_attempted_when_the_agent_itself_fails(self, client, graph) -> None:
        before = set(graph.nodes[AGENTS])
        real = graph.batch_create_edges

        async def refuse_permission(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == PERMISSION:
                raise RuntimeError("connection reset")
            return await real(edges, collection, transaction)
        graph.batch_create_edges = refuse_permission

        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helper", "mcpServers": self._TWO_MCP_SERVERS,
        })

        assert response.status_code == 500
        assert response.json()["detail"].startswith("We couldn't create this agent.")
        assert set(graph.nodes[AGENTS]) == before
        assert graph.nodes.get("agentMcpServers", {}) == {}
        assert len(graph.calls_to("begin_transaction")) == 1


class TestTemplates:
    @pytest.fixture
    def tgraph(self, graph) -> InMemoryGraph:
        graph.add_template("tpl", "alice")
        return graph

    def test_create_template_is_owned_by_the_caller(self, client, graph) -> None:
        response = client.post("/api/v1/agent/template/create", headers=as_user("alice"), json={
            "name": "T", "description": "d", "systemPrompt": "p", "orgId": "org-2",
        })
        assert response.status_code == 200
        template = response.json()["template"]
        assert template["orgId"] == "org-1"
        assert template["createdBy"] == user_key("alice")
        (edge,) = graph.edges_to(PERMISSION, f"agentTemplates/{template['_key']}")
        assert edge["_from"] == f"{USERS_COLL}/{user_key('alice')}" and edge["role"] == "OWNER"

    def test_create_template_requires_fields(self, client) -> None:
        response = client.post("/api/v1/agent/template/create", headers=as_user("alice"), json={"name": "T"})
        assert response.status_code == 400
        assert "'description' is required" in response.json()["detail"]

    def test_templates_are_private_to_their_owner(self, tgraph) -> None:
        c, _ = make_client(tgraph)
        assert c.get("/api/v1/agent/template/tpl", headers=as_user("alice")).status_code == 200
        for caller in ("bob", "mallory"):
            response = c.get("/api/v1/agent/template/tpl", headers=as_user(caller))
            assert response.status_code == 404
            assert c.get("/api/v1/agent/template/list", headers=as_user(caller)).json()["templates"] == []

    def test_only_the_owner_can_change_or_delete(self, tgraph) -> None:
        c, _ = make_client(tgraph)
        assert c.put("/api/v1/agent/template/tpl", headers=as_user("mallory"), json={"name": "x"}).status_code != 200
        assert c.delete("/api/v1/agent/template/tpl", headers=as_user("bob")).status_code != 200
        assert tgraph.nodes["agentTemplates"]["tpl"]["name"] == "Template tpl"
        assert tgraph.nodes["agentTemplates"]["tpl"]["isDeleted"] is False
        assert c.put("/api/v1/agent/template/tpl", headers=as_user("alice"), json={"name": "New"}).status_code == 200
        assert c.delete("/api/v1/agent/template/tpl", headers=as_user("alice")).status_code == 200
        assert tgraph.nodes["agentTemplates"]["tpl"]["name"] == "New"
        assert tgraph.nodes["agentTemplates"]["tpl"]["isDeleted"] is True

    @pytest.mark.parametrize("method", ["put", "delete"])
    @pytest.mark.parametrize("caller,template_id", [("alice", "nope"), ("bob", "tpl"), ("mallory", "tpl")])
    def test_a_missing_or_unseen_template_is_404(self, tgraph, method, caller, template_id) -> None:
        # The same answer for both, so a caller cannot tell whether a template they cannot see exists.
        c, _ = make_client(tgraph)
        response = c.request(method, f"/api/v1/agent/template/{template_id}", headers=as_user(caller), json={"name": "x"})
        assert response.status_code == 404
        assert tgraph.nodes["agentTemplates"]["tpl"]["name"] == "Template tpl"
        assert tgraph.nodes["agentTemplates"]["tpl"]["isDeleted"] is False

    @pytest.mark.parametrize("method", ["put", "delete"])
    def test_a_reader_cannot_change_or_delete(self, tgraph, method) -> None:
        tgraph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('bob')}", "_to": "agentTemplates/tpl", "type": "USER", "role": "READER"})
        c, _ = make_client(tgraph)
        response = c.request(method, "/api/v1/agent/template/tpl", headers=as_user("bob"), json={"name": "x"})
        assert response.status_code == 403
        assert tgraph.nodes["agentTemplates"]["tpl"]["name"] == "Template tpl"
        assert tgraph.nodes["agentTemplates"]["tpl"]["isDeleted"] is False

    @pytest.mark.parametrize("method,write", [("put", "update_agent_template"), ("delete", "delete_agent_template")])
    def test_a_failed_write_on_an_owned_template_is_500(self, tgraph, method, write) -> None:
        async def refuse(*args: object, **kwargs: object) -> bool:
            return False
        setattr(tgraph, write, refuse)
        c, _ = make_client(tgraph)
        response = c.request(method, "/api/v1/agent/template/tpl", headers=as_user("alice"), json={"name": "x"})
        assert response.status_code == 500

    @pytest.mark.parametrize("rollback_undoes_writes", [True, False], ids=["transactional", "auto_commit"])
    @pytest.mark.parametrize("how", ["raises", "returns_false"])
    def test_copy_whose_owner_edge_fails_is_not_left_behind(self, tgraph, how, rollback_undoes_writes) -> None:
        tgraph.rollback_undoes_writes = rollback_undoes_writes
        real = tgraph.batch_create_edges

        async def refuse_permission(edges: list[dict], collection: str, transaction: str | None = None) -> bool:
            if collection == PERMISSION:
                if how == "raises":
                    raise RuntimeError("write timed out on 10.0.0.7")
                return False
            return await real(edges, collection, transaction)
        tgraph.batch_create_edges = refuse_permission
        c, _ = make_client(tgraph)
        response = c.post("/api/v1/agent/template/tpl/clone", headers=as_user("alice"))
        assert response.status_code in (400, 500)
        _no_leak(response)
        assert set(tgraph.nodes["agentTemplates"]) == {"tpl"}
        assert tgraph.rolled_back and not tgraph.committed

    @pytest.mark.parametrize("caller", ["bob", "mallory"])
    def test_a_template_you_cannot_see_cannot_be_copied(self, tgraph, caller) -> None:
        c, _ = make_client(tgraph)
        response = c.post("/api/v1/agent/template/tpl/clone", headers=as_user(caller))
        assert response.status_code == 404
        assert set(tgraph.nodes["agentTemplates"]) == {"tpl"}

    def test_the_copy_belongs_to_whoever_made_it(self, tgraph) -> None:
        c, _ = make_client(tgraph)
        response = c.post("/api/v1/agent/template/tpl/clone", headers=as_user("alice"))
        assert response.status_code == 200
        copy_id = response.json()["templateId"]
        fetched = c.get(f"/api/v1/agent/template/{copy_id}", headers=as_user("alice"))
        assert fetched.status_code == 200
        assert fetched.json()["template"]["user_role"] == "OWNER"
        assert c.get(f"/api/v1/agent/template/{copy_id}", headers=as_user("bob")).status_code == 404

    @pytest.mark.parametrize("method,path", [
        ("get", "/api/v1/agent/template/list"),
        ("get", "/api/v1/agent/template/tpl"),
        ("delete", "/api/v1/agent/template/tpl"),
    ])
    def test_template_outages_are_reported_in_plain_words(self, tgraph, method, path) -> None:
        c, _ = make_client(tgraph)
        tgraph.fail({"get": "get_template", "delete": "delete_agent_template"}[method]
                    if "tpl" in path else "get_all_agent_templates")
        response = getattr(c, method)(path, headers=as_user("alice"))
        assert response.json()["detail"].startswith("We couldn't")
        _no_leak(response)


class TestGraphUnavailable:
    """The graph provider itself failing to come up (DB down at request time)."""

    @pytest.mark.parametrize("method,path,body", [
        ("get", "/api/v1/agent/private", None),
        ("get", "/api/v1/agent/", None),
        ("put", "/api/v1/agent/private", {"name": "x"}),
        ("post", "/api/v1/agent/create", {"name": "x"}),
        ("post", "/api/v1/agent/private/chat/stream", {"query": "hi"}),
        ("get", "/api/v1/agent/template/list", None),
        ("get", "/api/v1/agent/template/tpl", None),
        ("post", "/api/v1/agent/template/create", {"name": "T", "description": "d", "systemPrompt": "p"}),
        ("post", "/api/v1/agent/template/tpl/clone", None),
        ("put", "/api/v1/agent/template/tpl", {"name": "x"}),
        ("delete", "/api/v1/agent/template/tpl", None),
    ])
    def test_answer_is_a_plain_error_not_a_crash(self, graph, method, path, body) -> None:
        c, container = make_client(graph)
        container.graph_provider_error = ConnectionError("arangodb at 10.0.0.7:8529 refused the connection")
        kwargs = {"json": body} if body is not None else {}
        response = getattr(c, method)(path, headers=as_user("alice"), **kwargs)
        assert response.headers["content-type"].startswith("application/json")
        detail = response.json()["detail"]
        assert detail.startswith("We couldn't") or "try again" in detail.lower()
        _no_leak(response)


class TestServiceAgentConversionByNonOwner:
    """A service agent searches as its creator until bound and is shared with the
    whole organisation, so turning someone else's agent into one, or sharing it,
    is not an editor's call."""

    @staticmethod
    def _grant(graph: InMemoryGraph, name: str, agent: str, role: str) -> None:
        graph.add_edge(PERMISSION, {
            "_from": f"{USERS_COLL}/{user_key(name)}", "_to": f"{AGENTS}/{agent}",
            "type": "USER", "role": role,
        })

    @staticmethod
    def _role(monkeypatch: pytest.MonkeyPatch, answer: CallerRole) -> list[int]:
        asked: list[int] = []

        async def lookup(_request: object, _config: object) -> CallerRole:
            asked.append(1)
            return answer

        monkeypatch.setattr("app.api.routes.agent.fetch_caller_role", lookup)
        return asked

    @pytest.mark.parametrize("role", ["WRITER", "ORGANIZER"])
    def test_an_editor_who_is_not_an_administrator_cannot_convert(self, client, graph, monkeypatch, role) -> None:
        self._grant(graph, "bob", "private", role)
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/private", headers=as_user("bob"), json={"isServiceAccount": True})

        assert response.status_code == 403
        assert "owner or an administrator" in response.json()["detail"]
        assert not graph.nodes[AGENTS]["private"].get("isServiceAccount")
        assert _org_edges(graph, "private") == []
        assert not graph.calls_to("update_agent")

    def test_an_administrator_with_edit_rights_can_convert(self, client, graph, monkeypatch) -> None:
        self._grant(graph, "bob", "private", "WRITER")
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "admin"))

        # The builder sends the share flag along with a conversion.
        response = client.put(
            "/api/v1/agent/private", headers=as_user("bob"),
            json={"isServiceAccount": True, "shareWithOrg": True},
        )

        assert response.status_code == 200
        assert graph.nodes[AGENTS]["private"]["isServiceAccount"] is True
        assert len(_org_edges(graph, "private")) == 1

    def test_an_unconfirmed_role_saves_nothing(self, client, graph, monkeypatch) -> None:
        self._grant(graph, "bob", "private", "WRITER")
        self._role(monkeypatch, CallerRole(CallerRoleStatus.UNKNOWN))

        response = client.put("/api/v1/agent/private", headers=as_user("bob"), json={"isServiceAccount": True})

        assert response.status_code == 503
        assert not graph.nodes[AGENTS]["private"].get("isServiceAccount")
        assert _org_edges(graph, "private") == []

    def test_the_owner_converts_without_a_role_lookup(self, client, graph, monkeypatch) -> None:
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"isServiceAccount": True})

        assert response.status_code == 200
        assert graph.nodes[AGENTS]["private"]["isServiceAccount"] is True
        assert asked == []

    def test_a_writer_cannot_share_with_the_organisation(self, client, graph) -> None:
        self._grant(graph, "bob", "private", "WRITER")

        response = client.put("/api/v1/agent/private", headers=as_user("bob"), json={"shareWithOrg": True})

        assert response.status_code == 403
        assert _org_edges(graph, "private") == []

    def test_an_organizer_can_share_with_the_organisation(self, client, graph) -> None:
        self._grant(graph, "bob", "private", "ORGANIZER")

        response = client.put("/api/v1/agent/private", headers=as_user("bob"), json={"shareWithOrg": True})

        assert response.status_code == 200
        assert len(_org_edges(graph, "private")) == 1

    def test_a_writer_resaving_a_service_agent_unchanged_is_not_refused(self, client, graph, monkeypatch) -> None:
        """The builder resends every field on save; a flag that is not changing
        must not trip either check."""
        graph.nodes[AGENTS]["shared"]["isServiceAccount"] = True
        self._grant(graph, "bob", "shared", "WRITER")
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={
            "name": "Renamed", "isServiceAccount": True, "shareWithOrg": True,
            "serviceAccountUserId": None, "knowledge": [],
        })

        assert response.status_code == 200
        assert graph.nodes[AGENTS]["shared"]["name"] == "Renamed"
        assert asked == []

    def test_a_writer_resaving_an_unshared_agent_is_not_refused(self, client, graph) -> None:
        self._grant(graph, "bob", "private", "WRITER")

        response = client.put("/api/v1/agent/private", headers=as_user("bob"), json={
            "name": "Renamed", "isServiceAccount": False, "shareWithOrg": False,
        })

        assert response.status_code == 200
        assert graph.nodes[AGENTS]["private"]["name"] == "Renamed"


class TestUnboundServiceAgentKnowledgeByNonOwner:
    """An unbound service agent searches as its creator, so what it can reach is
    searched with the owner's access. Changing that is the owner's or an
    administrator's call; resending it unchanged is an ordinary save."""

    @pytest.fixture
    def service_agent(self, graph: InMemoryGraph) -> InMemoryGraph:
        graph.nodes[AGENTS]["shared"]["isServiceAccount"] = True
        # A service agent may only be given the org's team connectors; the save checks they exist.
        for key in ("conn-1", "conn-owner-only"):
            graph.add_node("apps", {"_key": key, "name": key, "type": "DRIVE", "scope": "team", "orgId": "org-1",
                                    "createdBy": "u-alice"})
        graph.add_node("agentKnowledge", {"_key": "kn-1", "connectorId": "conn-1", "filters": '{"recordGroups": ["g2", "g1"]}'})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/shared", "_to": "agentKnowledge/kn-1"})
        graph.add_edge(PERMISSION, {
            "_from": f"{USERS_COLL}/{user_key('bob')}", "_to": f"{AGENTS}/shared", "type": "USER", "role": "WRITER",
        })
        return graph

    @staticmethod
    def _role(monkeypatch: pytest.MonkeyPatch, answer: CallerRole) -> list[int]:
        asked: list[int] = []

        async def lookup(_request: object, _config: object) -> CallerRole:
            asked.append(1)
            return answer

        monkeypatch.setattr("app.api.routes.agent.fetch_caller_role", lookup)
        return asked

    @staticmethod
    def _connectors(graph: InMemoryGraph) -> set[str]:
        return {n["connectorId"] for n in graph.nodes.get("agentKnowledge", {}).values()}

    ADDED = {"knowledge": [
        {"connectorId": "conn-1", "filters": {"recordGroups": ["g1", "g2"]}},
        {"connectorId": "conn-owner-only"},
    ]}

    def test_an_editor_cannot_add_a_source(self, client, service_agent, monkeypatch) -> None:
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json=self.ADDED)

        assert response.status_code == 403
        assert "owner or an administrator" in response.json()["detail"]
        assert self._connectors(service_agent) == {"conn-1"}

    def test_an_editor_cannot_widen_a_source(self, client, service_agent, monkeypatch) -> None:
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={"knowledge": [{"connectorId": "conn-1"}]})

        assert response.status_code == 403

    def test_an_editor_cannot_drop_the_limit_of_a_source_listed_twice(self, client, service_agent, monkeypatch) -> None:
        """Search keeps a duplicated source's limit, so sending it whole widens it."""
        service_agent.add_node("agentKnowledge", {"_key": "kn-2", "connectorId": "conn-1", "filters": ""})
        service_agent.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/shared", "_to": "agentKnowledge/kn-2"})
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={"knowledge": [{"connectorId": "conn-1"}]})

        assert response.status_code == 403

    def test_an_editor_cannot_change_sources_by_also_naming_a_service_account(self, client, service_agent, monkeypatch) -> None:
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={**self.ADDED, "serviceAccountUserId": "u-account"})

        assert response.status_code == 403
        assert self._connectors(service_agent) == {"conn-1"}
        assert not service_agent.nodes[AGENTS]["shared"].get("serviceAccountUserId")

    def test_an_unconfirmed_role_saves_nothing(self, client, service_agent, monkeypatch) -> None:
        self._role(monkeypatch, CallerRole(CallerRoleStatus.UNKNOWN))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json=self.ADDED)

        assert response.status_code == 503
        assert self._connectors(service_agent) == {"conn-1"}

    def test_an_editor_resaving_the_same_sources_is_not_refused(self, client, service_agent, monkeypatch) -> None:
        """The builder resends the sources on every save, as an object and in its own order."""
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json={
            "name": "Renamed", "knowledge": [{"connectorId": "conn-1", "filters": {"recordGroups": ["g1", "g2"], "records": []}}],
        })

        assert response.status_code == 200
        assert service_agent.nodes[AGENTS]["shared"]["name"] == "Renamed"
        assert asked == []

    def test_an_administrator_can_change_the_sources(self, client, service_agent, monkeypatch) -> None:
        self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "admin"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json=self.ADDED)

        assert response.status_code == 200
        assert self._connectors(service_agent) == {"conn-1", "conn-owner-only"}

    def test_the_owner_changes_the_sources_without_a_role_lookup(self, client, service_agent, monkeypatch) -> None:
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("alice"), json=self.ADDED)

        assert response.status_code == 200
        assert asked == []

    def test_a_bound_service_agent_is_not_limited(self, client, service_agent, monkeypatch) -> None:
        """A bound agent searches as its service account, not as the owner."""
        service_agent.nodes[AGENTS]["shared"]["serviceAccountUserId"] = "u-account"
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json=self.ADDED)

        assert response.status_code == 200
        assert asked == []

    def test_a_regular_agent_is_not_limited(self, client, service_agent, monkeypatch) -> None:
        """A regular agent searches as whoever is chatting."""
        service_agent.nodes[AGENTS]["shared"]["isServiceAccount"] = False
        asked = self._role(monkeypatch, CallerRole(CallerRoleStatus.VALID, "member"))

        response = client.put("/api/v1/agent/shared", headers=as_user("bob"), json=self.ADDED)

        assert response.status_code == 200
        assert asked == []
