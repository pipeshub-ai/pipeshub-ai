"""A service agent searches with an access that is not its editor's. Of a source the editor cannot open, a save keeps the
limit, narrows it or removes the source; anything else gets one answer, the same for a source that is gone."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.modules.agents.service.agent_service import AgentService, AgentWriteHooks
from app.modules.agents.service.models import AgentActor, AgentPatch
from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    USERS,
    USERS_COLL,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)
from tests.support.edition import (  # noqa: F401 - fixtures
    default_chat_hooks,
    org_wide_service_account_agents,
)
from tests.support.edition_defaults import (
    NEW_SERVICE_AGENT,
    SERVICE_AGENTS_ARE_BOUND,
    add_service_agent_accounts,
    service_agent_caller,  # noqa: F401 - a fixture, used by name
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi.testclient import TestClient

CLOSED = ["no-such-source", "kb-bob", "drive-bob", "drive-limited"]
SERVICE_AGENTS = ["sa", "sa-bound"]
STORED = {"records": ["f1", "f2"], "recordGroups": ["g1"]}
NOT_WIDER = (400, "You can keep, reduce or remove what this agent searches in a source you can't open, not extend it. "
                  "Load the agent again if it has changed.")
NOT_BACK = (400, "This version searches a source that is gone or that you can't open, so it can't be brought back.")
NOT_REBOUND = (400, "Invalid request: This agent has a source that is gone or that you can't open, "
                    "so what it searches as can't be changed. "
                    "Remove that source and try again.")
CHANGED = (409, "This agent was changed while you were saving. Reload it to see the change, then save again.")


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    for key, kind, scope, limit in (
        ("kb-bob", "KB", "personal", None),
        ("drive-bob", "DRIVE", "personal", None),
        ("drive-limited", "DRIVE", "team", "CREATOR"),
        ("drive-team", "DRIVE", "team", None),
    ):
        g.add_node("apps", {"_key": key, "name": f"{key} name", "type": kind, "scope": scope, "orgId": "org-1",
                            "createdBy": "u-bob", "accessLimit": limit})
    return g


@pytest.fixture
def client(graph: InMemoryGraph) -> TestClient:
    return make_client(graph)[0]


def _agent(graph: InMemoryGraph, kind: str, source: str, filters: dict[str, Any]) -> str:
    """An agent of alice's that somebody gave ``source``, limited as ``filters`` say."""
    key = f"{kind}-{source}"
    fields: dict[str, Any] = {} if kind == "plain" else {"isServiceAccount": True}
    if kind == "sa-bound":
        fields["serviceAccountUserId"] = "u-svc"
    graph.add_agent(key, "alice", **fields)
    graph.add_node("agentKnowledge", {"_key": f"k-{key}", "connectorId": source, "filters": json.dumps(filters)})
    graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{key}", "_to": f"agentKnowledge/k-{key}"})
    return key


def _knowledge(graph: InMemoryGraph, agent: str) -> dict[str, dict[str, Any]]:
    nodes = [graph.nodes["agentKnowledge"][e["_to"].split("/", 1)[1]] for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/{agent}")]
    return {n["connectorId"]: {k: v for k, v in json.loads(n["filters"]).items() if v} for n in nodes}


def _save(client: TestClient, agent: str, source: str, *filters: dict[str, Any], **fields: Any) -> tuple[int, str]:  # noqa: ANN401 - any agent field
    """The answer to a save that lists ``source`` once for each of ``filters``, without the source's id."""
    knowledge = [{"connectorId": source, "filters": f} for f in filters]
    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"knowledge": knowledge, **fields})
    return response.status_code, str(response.json().get("detail")).replace(source, "<source>")


def _roll_back(client: TestClient, agent: str, source: str, version: int) -> tuple[int, str]:
    with patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock):
        response = client.post(f"/api/v1/agent/{agent}/versions/{version}/rollback", headers=as_user("alice"), json={})
    return response.status_code, str(response.json().get("detail")).replace(source, "<source>")


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
@pytest.mark.parametrize("sent", [
    [{}],
    [{"records": [], "recordGroups": []}],
    [{"records": ["f1", "f2", "f3"], "recordGroups": ["g1"]}],
    [{"records": ["f3"]}],
    [{"records": ["open-item"]}],
    [{"records": ["g1"]}],
    [{**STORED, "paths": ["/all"]}],
    [{"Records": ["f1"]}],
    [STORED, {}],
    [STORED, {"records": ["f1", "f3"]}],
], ids=["no limit", "empty lists", "one more", "another", "another the caller can open", "in the other list", "unknown filter",
        "misspelled filter", "listed again whole", "listed again with one more"])
def test_a_wider_limit_is_refused_in_the_same_words_for_a_closed_and_a_gone_source(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str, sent: list[dict[str, Any]],
) -> None:
    graph.let_open("alice", "open-item")
    agent = _agent(graph, kind, source, STORED)

    assert _save(client, agent, source, *sent) == NOT_WIDER
    assert not graph.calls_to("update_agent")
    assert _knowledge(graph, agent) == {source: STORED}


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
@pytest.mark.parametrize(("sent", "kept"), [
    ([STORED], STORED),
    ([{"recordGroups": [" g1 "], "records": ["f2", "f1", "f1"]}], None),
    ([{"records": ["f2"]}], {"records": ["f2"]}),
    ([{}, {"records": ["f2"]}], {"records": ["f2"]}),
    ([], {}),
], ids=["as it is", "as it is, spelled differently", "narrower", "listed twice, the last narrower", "removed"])
def test_the_limit_is_kept_narrowed_or_removed_with_its_source(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str, sent: list[dict[str, Any]], kept: dict[str, Any] | None,
) -> None:
    agent = _agent(graph, kind, source, STORED)

    assert _save(client, agent, source, *sent)[0] == 200
    if kept is not None:
        assert _knowledge(graph, agent) == ({source: kept} if kept else {})


@pytest.mark.parametrize("source", CLOSED)
def test_a_filter_this_version_does_not_know_is_kept_and_not_dropped(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    stored = {**STORED, "paths": ["/a"]}
    agent = _agent(graph, "sa", source, stored)

    assert _save(client, agent, source, stored)[0] == 200
    assert _save(client, agent, source, STORED) == NOT_WIDER


@pytest.mark.parametrize("source", CLOSED)
def test_a_first_limit_names_only_nodes_of_that_source_the_caller_can_open(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    for key, connector in (("inside", source), ("inside-closed", source), ("elsewhere", "drive-team")):
        graph.add_node("records", {"_key": key, "connectorId": connector, "orgId": "org-1"})
    graph.let_open("alice", "inside", "elsewhere")
    agent = _agent(graph, "sa-bound", source, {})

    for ids in (["inside-closed"], ["elsewhere"], ["made-up"], ["inside", "elsewhere"]):
        assert _save(client, agent, source, {"records": ids}) == NOT_WIDER
    assert _save(client, agent, source, {"recordGroups": ["inside"]}) == NOT_WIDER
    assert _save(client, agent, source, {"records": ["inside"]})[0] == 200
    assert _knowledge(graph, agent) == {source: {"records": ["inside"]}}


def test_a_source_attached_beside_it_does_not_lift_the_limit(client: TestClient, graph: InMemoryGraph) -> None:
    """An id that is itself a source of the agent is not read as a limit."""
    agent = _agent(graph, "sa-bound", "kb-bob", {"recordGroups": ["drive-team"]})
    knowledge = [{"connectorId": "kb-bob", "filters": {"recordGroups": ["drive-team"]}}, {"connectorId": "drive-team"}]

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"knowledge": knowledge})

    assert (response.status_code, response.json()["detail"]) == NOT_WIDER


@pytest.mark.parametrize("source", CLOSED)
def test_another_account_is_chosen_only_once_the_closed_source_is_removed(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-svc2", "userId": "u-svc2", "orgId": "org-1", "kind": "service", "isActive": True})
    agent = _agent(graph, "sa-bound", source, STORED)
    with patch("app.api.routes.agent._only_an_administrator_may_bind", new_callable=AsyncMock):
        assert _save(client, agent, source, {}, serviceAccountUserId="u-svc2") == NOT_WIDER
        assert _save(client, agent, source, STORED, serviceAccountUserId="u-svc2") == NOT_REBOUND
        assert graph.nodes[AGENTS][agent]["serviceAccountUserId"] == "u-svc"
        assert _knowledge(graph, agent) == {source: STORED}
        assert _save(client, agent, source, serviceAccountUserId="u-svc2")[0] == 200
    assert graph.nodes[AGENTS][agent]["serviceAccountUserId"] == "u-svc2"
    assert _knowledge(graph, agent) == {}


@pytest.mark.parametrize("source", CLOSED)
@pytest.mark.parametrize("change", ["another account", "conversion"])
def test_a_source_left_out_of_the_answer_counts_when_the_agent_searches_as_someone_else(
    client: TestClient, graph: InMemoryGraph, source: str, change: str,
) -> None:
    # Everything the source is limited to is in the trash: the editor is not shown the source, and a save puts it back.
    graph.add_node(USERS_COLL, {"_key": "k-svc2", "userId": "u-svc2", "orgId": "org-1", "kind": "service", "isActive": True})
    graph.add_node("records", {"_key": "f1", "orgId": "org-1", "isDeleted": True})
    agent = _agent(graph, "sa-bound" if change == "another account" else "plain", source, {"records": ["f1"]})
    fields = {"serviceAccountUserId": "u-svc2"} if change == "another account" else {
        "isServiceAccount": True, "serviceAccountUserId": "u-svc2"}
    before = copy.deepcopy(graph.nodes[AGENTS][agent])
    with patch("app.api.routes.agent._only_an_administrator_may_bind", new_callable=AsyncMock):
        assert _save(client, agent, source, **fields) == NOT_REBOUND
        assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}
        assert graph.nodes[AGENTS][agent] == before
        assert _save(client, agent, source, name="Renamed")[0] == 200      # a save that changes neither is not held up
    assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
def test_a_rollback_does_not_widen_the_limit_or_bring_the_source_back(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str,
) -> None:
    agent = _agent(graph, kind, source, STORED)
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "one"}).status_code == 200
    assert _save(client, agent, source, {"records": ["f1"]})[0] == 200

    assert _roll_back(client, agent, source, 1) == NOT_BACK
    assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}

    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "three"}).status_code == 200
    assert _roll_back(client, agent, source, 2)[0] == 201
    assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}

    assert _save(client, agent, source)[0] == 200
    assert _roll_back(client, agent, source, 2) == NOT_BACK
    assert _knowledge(graph, agent) == {}


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
@pytest.mark.parametrize(("version", "now"), [
    (STORED, {"recordGroups": ["g1"]}),
    (STORED, {"records": ["f1", "f2"]}),
    ({}, {"records": ["f1"]}),
    ({}, {"recordGroups": ["g1"]}),
], ids=["more records", "more groups", "no limit, now records", "no limit, now groups"])
def test_a_rollback_does_not_lift_a_limit_set_since(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str, version: dict[str, Any], now: dict[str, Any],
) -> None:
    agent = _agent(graph, kind, source, version)
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "one"}).status_code == 200
    _store_limit(graph, agent, source, now)

    assert _roll_back(client, agent, source, 1) == NOT_BACK
    assert _knowledge(graph, agent) == {source: now}


@pytest.mark.parametrize("source", ["kb-bob", "drive-team"])
def test_a_source_the_caller_can_open_takes_any_limit(client: TestClient, graph: InMemoryGraph, source: str) -> None:
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('alice')}", "_to": f"apps/{source}", "type": "USER", "role": "READER"})
    graph.let_open("alice", "open-item")
    agent = _agent(graph, "sa-bound", source, STORED)

    assert _save(client, agent, source, {"records": ["f1", "open-item"]})[0] == 200
    assert _save(client, agent, source, {})[0] == 200


@pytest.mark.parametrize("source", CLOSED)
def test_an_agent_that_searches_as_its_asker_takes_any_limit(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    agent = _agent(graph, "plain", source, STORED)
    assert _save(client, agent, source, {})[0] == 200


def test_access_that_cannot_be_read_refuses_a_wider_limit_as_an_outage(
    client: TestClient, graph: InMemoryGraph,
) -> None:
    agent = _agent(graph, "sa-bound", "kb-bob", STORED)
    graph.fail("check_access")

    status, detail = _save(client, agent, "kb-bob", {})

    assert status == 503
    assert "couldn't be checked" in detail
    assert not graph.calls_to("update_agent")


def _meanwhile(graph: InMemoryGraph, change: Callable[[], None]) -> None:
    """``change`` is saved by somebody else after the next save read the agent and before it writes the sources."""
    real, left = graph.begin_transaction, [change]

    async def begin(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401 - the provider's arguments
        if left:
            left.pop()()
        return await real(*args, **kwargs)
    graph.begin_transaction = begin


def _store_limit(graph: InMemoryGraph, agent: str, source: str, limit: dict[str, Any] | None) -> None:
    """The agent's one source as a save stores it, under a new key; None: the source removed."""
    graph.nodes["agentKnowledge"] = {}
    graph.edges["agentHasKnowledge"] = []
    if limit is not None:
        graph.add_node("agentKnowledge", {"_key": "k-new", "connectorId": source, "filters": json.dumps(limit)})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{agent}", "_to": "agentKnowledge/k-new"})


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
@pytest.mark.parametrize("owners", [{"records": ["f1"]}, None], ids=["limited", "removed"])
def test_a_save_under_way_does_not_undo_a_limit_set_meanwhile(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str, owners: dict[str, Any] | None,
) -> None:
    agent = _agent(graph, kind, source, {})
    _meanwhile(graph, lambda: _store_limit(graph, agent, source, owners))

    assert _save(client, agent, source, {}) == CHANGED
    assert _knowledge(graph, agent) == ({} if owners is None else {source: owners})

    if owners is not None:
        assert _save(client, agent, source, owners)[0] == 200


def test_a_refused_save_changes_nothing(client: TestClient, graph: InMemoryGraph) -> None:
    agent = _agent(graph, "plain", "drive-bob", STORED)
    graph.add_node("agentToolsets", {"_key": "ts-old", "name": "slack"})
    graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/{agent}", "_to": "agentToolsets/ts-old"})
    before = copy.deepcopy((graph.nodes, graph.edges))
    _meanwhile(graph, lambda: graph.nodes[AGENTS][agent].update(isServiceAccount=True))

    assert _save(
        client, agent, "drive-bob", {}, name="renamed", description="new", tags=["t"], shareWithOrg=True, toolsets=[],
    ) == CHANGED

    before[0][AGENTS][agent]["isServiceAccount"] = True
    assert (graph.nodes, graph.edges) == before


def _with_tools(graph: InMemoryGraph, agent: str) -> None:
    """A tool of each kind on ``agent``."""
    graph.add_node("agentTools", {"_key": "t-slack", "name": "post_message"})
    graph.add_node("agentToolsets", {"_key": "ts-slack", "name": "slack"})
    graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/{agent}", "_to": "agentToolsets/ts-slack"})
    graph.add_edge("toolsetHasTool", {"_from": "agentToolsets/ts-slack", "_to": "agentTools/t-slack"})
    graph.add_node("agentMcpServers", {"_key": "mcp-git", "name": "git", "instanceId": "inst-git", "allTools": True})
    graph.add_edge("agentHasMcpServer", {"_from": f"{AGENTS}/{agent}", "_to": "agentMcpServers/mcp-git"})
    graph.nodes[AGENTS][agent]["apiToolsetTools"] = ["crm:list"]


def _tools(graph: InMemoryGraph, agent: str) -> dict[str, Any]:
    """The tool lists of ``agent`` as they are stored."""
    return copy.deepcopy({
        "toolsets": graph.edges_from("agentHasToolset", f"{AGENTS}/{agent}"),
        "mcpServers": graph.edges_from("agentHasMcpServer", f"{AGENTS}/{agent}"),
        "apiToolsetTools": graph.nodes[AGENTS][agent].get("apiToolsetTools"),
    })


@pytest.fixture
def an_admin_saves() -> Iterator[None]:
    """Only an org admin changes a service agent's tools."""
    role = CallerRole(CallerRoleStatus.VALID, "admin")
    with patch("app.api.routes.agent.fetch_caller_role", AsyncMock(return_value=role)):
        yield


@pytest.mark.usefixtures("an_admin_saves")
@pytest.mark.parametrize("tools", [{"toolsets": []}, {"mcpServers": []}, {"apiToolsetTools": []}], ids=lambda t: next(iter(t)))
def test_a_save_of_a_service_agents_tools_is_checked_against_the_agent_as_it_is_now(
    client: TestClient, graph: InMemoryGraph, tools: dict[str, Any],
) -> None:
    agent = _agent(graph, "sa-bound", "drive-team", STORED)
    _with_tools(graph, agent)  # so that an empty list changes them: a list sent as it is stored is not saved
    before = _tools(graph, agent)
    _meanwhile(graph, lambda: graph.nodes[AGENTS][agent].update(serviceAccountUserId=None))

    def save(**body: Any) -> tuple[int, str]:  # noqa: ANN401 - any agent field
        response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body)
        return response.status_code, str(response.json().get("detail"))

    assert save(name="renamed")[0] == 200      # names none of it: the agent is not held
    assert not graph.calls_to("begin_transaction")
    assert save(name="again", **tools) == CHANGED
    assert graph.nodes[AGENTS][agent]["name"] == "renamed"
    assert _tools(graph, agent) == before


@pytest.mark.parametrize("tools", [
    {"toolsets": [{"name": "slack", "tools": [{"name": "post_message"}]}]},
    {"mcpServers": [{"name": "git", "instanceId": "inst-git", "allTools": True}]},
    {"apiToolsetTools": ["crm:list"]},
], ids=lambda t: next(iter(t)))
def test_tools_sent_as_they_were_read_do_not_undo_a_change_made_meanwhile(
    client: TestClient, graph: InMemoryGraph, tools: dict[str, Any],
) -> None:
    agent = _agent(graph, "sa-bound", "drive-team", STORED)
    _with_tools(graph, agent)
    real, theirs = graph.update_agent, {}

    async def after_another_save(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 - the provider's arguments
        graph.edges["agentHasToolset"] = []
        graph.edges["agentHasMcpServer"] = []
        graph.nodes[AGENTS][agent].update(serviceAccountUserId=None, apiToolsetTools=["crm:update"])
        theirs.update(_tools(graph, agent))
        return await real(*args, **kwargs)
    graph.update_agent = after_another_save

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"name": "renamed", **tools})

    assert response.status_code == 200, response.json()
    assert graph.nodes[AGENTS][agent]["name"] == "renamed"
    assert _tools(graph, agent) == theirs
    assert graph.nodes[AGENTS][agent]["serviceAccountUserId"] is None


@pytest.mark.parametrize("fields", [{}, {"isServiceAccount": False}], ids=["sources alone", "with what it was"])
def test_a_save_under_way_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(
    client: TestClient, graph: InMemoryGraph, fields: dict[str, Any],
) -> None:
    agent = _agent(graph, "plain", "drive-bob", STORED)
    _meanwhile(graph, lambda: graph.nodes[AGENTS][agent].update(isServiceAccount=True))

    assert _save(client, agent, "drive-bob", {}, **fields) == CHANGED
    assert _knowledge(graph, agent) == {"drive-bob": STORED}
    assert graph.nodes[AGENTS][agent]["isServiceAccount"] is True


def test_a_plain_save_does_not_turn_a_service_agent_back(client: TestClient, graph: InMemoryGraph) -> None:
    agent = _agent(graph, "plain", "drive-team", {})
    real = graph.update_agent

    async def after_the_conversion(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 - the provider's arguments
        graph.nodes[AGENTS][agent].update(isServiceAccount=True, serviceAccountUserId="u-svc")
        return await real(*args, **kwargs)
    graph.update_agent = after_the_conversion

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"),
                          json={"name": "n", "isServiceAccount": False, "serviceAccountUserId": None})

    assert response.status_code == 200
    assert (graph.nodes[AGENTS][agent]["isServiceAccount"], graph.nodes[AGENTS][agent]["serviceAccountUserId"]) == (True, "u-svc")


@pytest.mark.usefixtures(
    "org_wide_service_account_agents", "default_chat_hooks", "default_caller_policy", "service_agent_caller",
)
@pytest.mark.parametrize("sends_sources", [True, False])
def test_an_agent_whose_limit_was_removed_meanwhile_is_not_turned_into_a_service_agent(
    client: TestClient, graph: InMemoryGraph, sends_sources: bool,
) -> None:
    # With the limit gone, the second save adds its folders and records anew: alice can open them.
    graph.let_open("alice", *STORED["records"], *STORED["recordGroups"])
    agent = _agent(graph, "plain", "drive-team", STORED)
    add_service_agent_accounts(graph)
    body: dict[str, Any] = dict(NEW_SERVICE_AGENT)
    if sends_sources:
        body["knowledge"] = [{"connectorId": "drive-team", "filters": STORED}]
    _meanwhile(graph, lambda: _store_limit(graph, agent, "drive-team", {}))

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body)

    def shared() -> bool:
        return any(e["type"] == "ORG" for e in graph.edges_to(PERMISSION, f"{AGENTS}/{agent}"))
    assert (response.status_code, response.json()["detail"]) == CHANGED
    assert not graph.nodes[AGENTS][agent].get("isServiceAccount")
    assert not shared()
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body).status_code == 200
    assert graph.nodes[AGENTS][agent]["isServiceAccount"] is True
    assert shared()


@pytest.mark.parametrize("sent", [{}, {"records": ["f1", "open-item"]}], ids=["whole", "wider"])
def test_a_save_under_way_does_not_widen_an_agent_that_lost_its_account_meanwhile(
    client: TestClient, graph: InMemoryGraph, sent: dict[str, Any],
) -> None:
    graph.let_open("alice", "open-item")
    agent = _agent(graph, "sa-bound", "drive-team", {"records": ["f1"]})
    _meanwhile(graph, lambda: graph.nodes[AGENTS][agent].update(serviceAccountUserId=None))

    assert _save(client, agent, "drive-team", sent) == CHANGED
    assert _knowledge(graph, agent) == {"drive-team": {"records": ["f1"]}}


# Where a service agent keeps an account, a save that removes it is refused before this.
@pytest.mark.parametrize("account", ["u-svc2"] if SERVICE_AGENTS_ARE_BOUND else ["u-svc2", None])
def test_the_account_is_not_changed_when_the_sources_were_meanwhile(
    client: TestClient, graph: InMemoryGraph, account: str | None,
) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-svc2", "userId": "u-svc2", "orgId": "org-1", "kind": "service", "isActive": True})
    agent = _agent(graph, "sa-bound", "drive-team", {"records": ["f1"]})
    _meanwhile(graph, lambda: _store_limit(graph, agent, "drive-team", {}))

    def choose() -> tuple[int, str]:
        response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"serviceAccountUserId": account})
        return response.status_code, str(response.json().get("detail"))
    with patch("app.api.routes.agent._only_an_administrator_may_bind", new_callable=AsyncMock):
        assert choose() == CHANGED
        assert graph.nodes[AGENTS][agent]["serviceAccountUserId"] == "u-svc"
        assert choose()[0] == 200
    assert graph.nodes[AGENTS][agent].get("serviceAccountUserId") == account


async def test_a_cancelled_save_does_not_leave_the_agent_locked(graph: InMemoryGraph) -> None:
    agent = _agent(graph, "sa", "kb-bob", STORED)
    real = graph.get_agent

    async def cancelled(*args: Any, transaction: str | None = None, **kwargs: Any) -> Any:  # noqa: ANN401 - the provider's arguments
        if transaction:
            raise asyncio.CancelledError
        return await real(*args, **kwargs)
    graph.get_agent = cancelled

    async def closed(source_ids: list[str]) -> list[str]:
        return source_ids
    service = AgentService(graph, MagicMock(), logging.getLogger("test"), hooks=AgentWriteHooks(closed_sources=closed))
    with pytest.raises(asyncio.CancelledError):
        await service.update(
            AgentActor(user_key=user_key("alice"), user_id="u-alice", org_id="org-1"), agent,
            AgentPatch.model_validate({"knowledge": [{"connectorId": "kb-bob", "filters": STORED}]}),
        )

    assert graph.rolled_back == ["txn-1"]
    assert _knowledge(graph, agent) == {"kb-bob": STORED}


@pytest.mark.parametrize(("conflicts", "status"), [(0, 200), (2, 200), (99, 409)])
def test_a_save_waits_for_another_one_under_way(
    client: TestClient, graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, conflicts: int, status: int,
) -> None:
    """A store that refuses the second writer at once instead of letting it wait."""
    monkeypatch.setattr("app.modules.agents.service.agent_service._LOCK_DELAY_SECONDS", 0)
    agent = _agent(graph, "sa", "kb-bob", STORED)
    real, left = graph.update_node, [conflicts]

    async def refuse(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 - the provider's arguments
        if left[0]:
            left[0] -= 1
            raise RuntimeError("write-write conflict")
        return await real(*args, **kwargs)
    graph.update_node = refuse
    graph.is_write_conflict = lambda error: "write-write conflict" in str(error)

    assert _save(client, agent, "kb-bob", STORED)[0] == status
    assert len(graph.committed) == (1 if status == 200 else 0)
    assert set(graph.explicit_requests) == {True}
    assert _knowledge(graph, agent) == {"kb-bob": STORED}


# bob as an administrator: the source checks read the role on the request, the refusals ask for the caller's live role.
ADMIN = {"admin": {**USERS["bob"], "role": "admin"}}
MORE_OF_A_TEAM_CONNECTOR = (
    403, "Only the agent's owner or an administrator can let this service agent search more of a team connector. "
         "You can add one that you have access to, limited to items you can open.")


def _edited_by_bob(graph: InMemoryGraph, kind: str, filters: dict[str, Any] | None) -> str:
    """An agent of alice's with the team connector (None: without it), which bob may edit."""
    agent = _agent(graph, kind, "drive-team", filters or {})
    if filters is None:
        graph.edges["agentHasKnowledge"] = []
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('bob')}", "_to": f"{AGENTS}/{agent}", "type": "USER", "role": "WRITER"})
    return agent


def _put(client: TestClient, user: str, agent: str, *filters: dict[str, Any]) -> tuple[int, str]:
    body = {"knowledge": [{"connectorId": "drive-team", "filters": f} for f in filters]}
    response = client.put(f"/api/v1/agent/{agent}", headers=as_user(user), json=body)
    return response.status_code, str(response.json().get("detail"))


@pytest.fixture
def a_member_saves() -> Iterator[None]:
    role = CallerRole(CallerRoleStatus.VALID, "member")
    with patch("app.api.routes.agent.fetch_caller_role", AsyncMock(return_value=role)):
        yield


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("has_access", [False, True])
@pytest.mark.parametrize("sent", [
    [{}], [{"records": ["f1", "f2", "open-item"], "recordGroups": ["g1"]}], [{**STORED, "paths": ["/all"]}],
], ids=["no limit", "one more that the editor can open", "unknown filter"])
def test_an_editor_does_not_widen_a_team_connector_of_a_bound_service_agent(
    client: TestClient, graph: InMemoryGraph, has_access: bool, sent: list[dict[str, Any]],
) -> None:
    """Everybody may be given the connector, but what is in it is open to each person only in part."""
    graph.let_open("bob", "open-item", *(["drive-team"] if has_access else []))
    agent = _edited_by_bob(graph, "sa-bound", STORED)

    assert _put(client, "bob", agent, *sent) == MORE_OF_A_TEAM_CONNECTOR
    assert _knowledge(graph, agent) == {"drive-team": STORED}
    assert not graph.calls_to("update_agent")


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize(("sent", "kept"), [([STORED], {"drive-team": STORED}), ([{"records": ["f2"]}], {"drive-team": {"records": ["f2"]}}), ([], {})],
                         ids=["as it is", "narrower", "removed"])
def test_an_editor_keeps_narrows_or_removes_a_team_connector(
    client: TestClient, graph: InMemoryGraph, sent: list[dict[str, Any]], kept: dict[str, Any],
) -> None:
    agent = _edited_by_bob(graph, "sa-bound", STORED)
    assert _put(client, "bob", agent, *sent)[0] == 200
    assert _knowledge(graph, agent) == kept


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("whole", [{}, {"records": []}, {"Records": ["open-item"]}], ids=["no limit", "empty list", "misspelled filter"])
def test_an_editor_with_access_does_not_lift_a_limit_by_removing_and_adding_the_connector(
    client: TestClient, graph: InMemoryGraph, whole: dict[str, Any],
) -> None:
    graph.let_open("bob", "drive-team", "open-item")
    agent = _edited_by_bob(graph, "sa-bound", STORED)

    assert _put(client, "bob", agent)[0] == 200
    assert _put(client, "bob", agent, whole) == MORE_OF_A_TEAM_CONNECTOR
    assert _knowledge(graph, agent) == {}


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize(("opens", "status"), [
    (["drive-team", "open-item"], 200), (["drive-team"], 400), (["open-item"], 400), ([], 400),
], ids=["both", "only the connector", "only the item", "neither"])
def test_an_editor_adds_a_team_connector_limited_to_items_they_can_open(
    client: TestClient, graph: InMemoryGraph, opens: list[str], status: int,
) -> None:
    graph.let_open("bob", *opens)
    agent = _edited_by_bob(graph, "sa-bound", None)

    assert _put(client, "bob", agent, {"records": ["open-item"]})[0] == status
    assert _knowledge(graph, agent) == ({"drive-team": {"records": ["open-item"]}} if status == 200 else {})


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("limit", [{"records": ["open-item"]}, {}], ids=["limited", "whole"])
def test_a_team_connector_without_access_reads_like_one_that_does_not_exist(
    client: TestClient, graph: InMemoryGraph, limit: dict[str, Any],
) -> None:
    graph.let_open("bob", "open-item")
    agent = _edited_by_bob(graph, "sa-bound", None)
    answers = set()
    for source in ("drive-team", "no-such-source"):
        body = {"knowledge": [{"connectorId": source, "filters": limit}]}
        response = client.put(f"/api/v1/agent/{agent}", headers=as_user("bob"), json=body)
        answers.add((response.status_code, response.json()["detail"].replace(source, "<source>")))
    assert answers == {(400, "Invalid request: Knowledge source(s) not found: <source>.")}


@pytest.mark.usefixtures("a_member_saves")
def test_the_owner_of_a_bound_service_agent_widens_a_team_connector(client: TestClient, graph: InMemoryGraph) -> None:
    assert _put(client, "alice", _edited_by_bob(graph, "sa-bound", STORED), {})[0] == 200


@pytest.mark.usefixtures("an_admin_saves")
@pytest.mark.parametrize("stored", [STORED, None], ids=["widened", "added"])
def test_an_administrator_decides_over_a_team_connector(graph: InMemoryGraph, stored: dict[str, Any] | None) -> None:
    client, _ = make_client(graph, extra_users=ADMIN)
    agent = _edited_by_bob(graph, "sa-bound", stored)
    assert _put(client, "admin", agent, {})[0] == 200
    assert _knowledge(graph, agent) == {"drive-team": {}}


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("stored", [STORED, None], ids=["widened", "added"])
def test_an_ordinary_agent_takes_any_limit_of_a_team_connector(client: TestClient, graph: InMemoryGraph, stored: dict[str, Any] | None) -> None:
    assert _put(client, "bob", _edited_by_bob(graph, "plain", stored), {})[0] == 200


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("method", ["get_org_apps", "check_access"])
def test_a_team_connector_that_cannot_be_checked_is_not_added(client: TestClient, graph: InMemoryGraph, method: str) -> None:
    agent = _edited_by_bob(graph, "sa-bound", None)
    graph.fail(method)
    status, detail = _put(client, "bob", agent, {"records": ["open-item"]})
    assert status == 503
    assert "couldn't be checked" in detail
    assert _knowledge(graph, agent) == {}


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize(("user", "opens", "status"), [
    ("bob", ["drive-team"], 400), ("bob", ["hr"], 400), ("bob", ["drive-team", "hr"], 201), ("alice", [], 201), ("admin", [], 201),
], ids=["no access to the folder", "no access to the connector", "access to both", "the owner", "an administrator"])
@pytest.mark.parametrize("removed", [True, False], ids=["connector removed since", "another folder chosen since"])
def test_a_rollback_brings_a_folder_back_only_for_an_editor_who_can_open_it(
    graph: InMemoryGraph, user: str, opens: list[str], status: int, removed: bool,
) -> None:
    client, _ = make_client(graph, extra_users=ADMIN)
    agent = _edited_by_bob(graph, "sa-bound", {"recordGroups": ["hr"]})
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "one"}).status_code == 200
    if removed:
        assert _put(client, "alice", agent)[0] == 200
    else:
        _store_limit(graph, agent, "drive-team", {"recordGroups": ["other"]})
        if user == "bob":  # the connector is on the agent, so only the folder counts, and then what is wider
            status = 403 if "hr" in opens else 400
        else:  # version 1 is still the live one: the draft goes back to it and no new version is published
            status = 200
    before = _knowledge(graph, agent)
    graph.let_open("bob", *opens)

    role = CallerRole(CallerRoleStatus.VALID, "admin" if user == "admin" else "member")
    with patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock), \
         patch("app.api.routes.agent.fetch_caller_role", AsyncMock(return_value=role)):
        response = client.post(f"/api/v1/agent/{agent}/versions/1/rollback", headers=as_user(user), json={})

    assert response.status_code == status
    if status == 400:
        assert response.json()["detail"] == NOT_BACK[1]
    assert _knowledge(graph, agent) == ({"drive-team": {"recordGroups": ["hr"]}} if status in (200, 201) else before)


@pytest.mark.usefixtures("a_member_saves")
def test_a_rollback_does_not_widen_a_team_connector_for_an_editor(client: TestClient, graph: InMemoryGraph) -> None:
    agent = _edited_by_bob(graph, "sa-bound", {})
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "one"}).status_code == 200
    _store_limit(graph, agent, "drive-team", {"records": ["f1"]})
    with patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock):
        response = client.post(f"/api/v1/agent/{agent}/versions/1/rollback", headers=as_user("bob"), json={})
    assert (response.status_code, response.json()["detail"]) == MORE_OF_A_TEAM_CONNECTOR
    assert _knowledge(graph, agent) == {"drive-team": {"records": ["f1"]}}


@pytest.mark.usefixtures("an_admin_saves")
def test_a_conversion_is_checked_against_the_tools_the_agent_has_now(client: TestClient, graph: InMemoryGraph) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-svc", "userId": "u-svc", "orgId": "org-1", "kind": "service", "isActive": True})
    agent = _agent(graph, "plain", "drive-team", {})
    _meanwhile(graph, lambda: _with_tools(graph, agent))
    body = {"isServiceAccount": True, "serviceAccountUserId": "u-svc"}

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body)

    assert (response.status_code, response.json()["detail"]) == CHANGED
    assert not graph.nodes[AGENTS][agent].get("isServiceAccount")


@pytest.mark.usefixtures("a_member_saves")
@pytest.mark.parametrize("tools", [{"toolsets": []}, {"mcpServers": []}, {"apiToolsetTools": []}], ids=lambda t: next(iter(t)))
@pytest.mark.parametrize("change", ["converted", "tools", "nothing"])
def test_tools_of_an_ordinary_agent_are_saved_only_on_the_agent_that_was_read(
    client: TestClient, graph: InMemoryGraph, tools: dict[str, Any], change: str,
) -> None:
    agent = _agent(graph, "plain", "drive-team", {})
    _with_tools(graph, agent)
    before = _tools(graph, agent)
    changes = {"converted": {"isServiceAccount": True}, "tools": {"apiToolsetTools": ["crm:update"]}, "nothing": {}}
    _meanwhile(graph, lambda: graph.nodes[AGENTS][agent].update(changes[change]))

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=tools)

    if change == "nothing":
        assert response.status_code == 200
        return
    assert (response.status_code, response.json()["detail"]) == CHANGED
    assert _tools(graph, agent) == {**before, **({"apiToolsetTools": ["crm:update"]} if change == "tools" else {})}
