"""Which agents hold up the delete of a connector: those whose keeper can use it. The refusal names only the agents the
person deleting can open, and a check that cannot be made refuses the delete."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.agents.versions import AgentVersionStore
from app.connectors.api import router
from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    USERS_COLL,
    GraphOutage,
    InMemoryGraph,
    user_key,
)
from tests.unit.connectors.api.test_router_part2 import _make_request

IN_USE = "Cannot delete connector 'Drive': currently in use by "


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    g.add_node(USERS_COLL, {"_key": "k-svc", "userId": "u-svc", "orgId": "org-1", "kind": "service"})
    for key, kind, scope, limit in (
        ("personal", "DRIVE", "personal", None),
        ("limited", "DRIVE", "team", "CREATOR"),
        ("everyone", "DRIVE", "team", "ORG"),
        ("team", "DRIVE", "team", None),
        ("collection", "KB", "personal", None),
    ):
        g.add_node("apps", {"_key": key, "name": "Drive", "type": kind, "scope": scope, "orgId": "org-1",
                            "createdBy": "u-bob", "accessLimit": limit})
    g.add_agent("of-alice", "alice")
    g.add_agent("of-bob", "bob")
    g.add_agent("sa", "bob", isServiceAccount=True)
    g.add_agent("sa-bound", "bob", isServiceAccount=True, serviceAccountUserId="u-svc")
    return g


def _attach(graph: InMemoryGraph, connector: str, *agents: str) -> None:
    for agent in agents:
        graph.add_node("agentKnowledge", {"_key": f"{agent}-{connector}", "connectorId": connector, "filters": "{}"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{agent}", "_to": f"agentKnowledge/{agent}-{connector}"})


async def _delete(
    graph: InMemoryGraph, connector: str, monkeypatch: pytest.MonkeyPatch, *, user: str = "u-bob", is_admin: bool = False,
) -> tuple[int, str]:
    """The answer of the delete, which is not started further than its check."""
    app = graph.nodes["apps"][connector]
    request = _make_request(user_id=user, org_id="org-1", is_admin=is_admin)
    request.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(return_value=dict(app))
    started = AsyncMock(return_value=True)
    monkeypatch.setattr(router, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(router, "removal_audience", AsyncMock(return_value=[]))
    monkeypatch.setattr(router, "request_connector_delete", started)
    monkeypatch.setattr(router, "tell_of_removal", AsyncMock())
    try:
        response = await router.delete_connector_instance(connector, request, graph)
    except HTTPException as e:
        started.assert_not_awaited()
        return e.status_code, str(e.detail)
    started.assert_awaited_once()
    return response.status_code, json.loads(response.body)["status"]


@pytest.mark.parametrize("connector", ["personal", "limited"])
@pytest.mark.parametrize(("user", "is_admin"), [("u-bob", False), ("u-carol", True)], ids=["creator", "admin"])
async def test_an_agent_whose_owner_cannot_use_the_connector_does_not_hold_up_the_delete(
    graph, monkeypatch, connector: str, user: str, is_admin: bool,
) -> None:
    _attach(graph, connector, "of-alice")
    assert await _delete(graph, connector, monkeypatch, user=user, is_admin=is_admin) == (202, "DELETING")


@pytest.mark.parametrize("connector", ["personal", "limited", "everyone", "team"])
async def test_an_agent_of_the_connectors_creator_holds_it_up(graph, monkeypatch, connector: str) -> None:
    _attach(graph, connector, "of-bob", "of-alice")
    status, detail = await _delete(graph, connector, monkeypatch)
    assert status == 409
    both = connector in ("everyone", "team")
    assert detail == IN_USE + (
        "2 agents ('Agent of-bob' and 1 more). Remove it from all agents first." if both
        else "agent 'Agent of-bob'. Remove it from the agent first.")


async def test_an_agent_whose_owner_was_given_the_connector_holds_it_up(graph, monkeypatch) -> None:
    _attach(graph, "personal", "of-alice")
    graph.let_open("alice", "personal")
    assert await _delete(graph, "personal", monkeypatch) == (
        409, IN_USE + "an agent you can't open. Its owner has to remove it from the agent first.")


async def test_an_agent_shared_with_the_person_deleting_is_named(graph, monkeypatch) -> None:
    _attach(graph, "team", "of-alice")
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('bob')}", "_to": f"{AGENTS}/of-alice", "type": "USER", "role": "READER"})
    assert await _delete(graph, "team", monkeypatch) == (
        409, IN_USE + "agent 'Agent of-alice'. Remove it from the agent first.")


@pytest.mark.parametrize("agent", ["sa", "sa-bound"])
@pytest.mark.parametrize(("connector", "status"), [("personal", 202), ("limited", 202), ("everyone", 409), ("team", 409)])
async def test_a_service_agent_holds_up_only_what_everyone_shares(graph, monkeypatch, agent: str, connector: str, status: int) -> None:
    _attach(graph, connector, agent)
    assert (await _delete(graph, connector, monkeypatch))[0] == status


@pytest.mark.parametrize(("agent", "opens", "status"), [("sa", True, 202), ("sa-bound", False, 202), ("sa-bound", True, 409)])
async def test_a_service_agent_holds_up_a_collection_its_account_can_open(graph, monkeypatch, agent: str, opens: bool, status: int) -> None:
    _attach(graph, "collection", agent)
    if opens:
        graph.let_open("svc", "collection")
    assert (await _delete(graph, "collection", monkeypatch))[0] == status


@pytest.mark.parametrize("account_now", [None, "u-other"])
@pytest.mark.parametrize(("opens", "status"), [(True, 409), (False, 202)])
async def test_a_service_agent_holds_up_what_its_published_version_searches(
    graph, monkeypatch, account_now: str | None, opens: bool, status: int,
) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-other", "userId": "u-other", "orgId": "org-1", "kind": "service"})
    _attach(graph, "collection", "sa-bound")
    if opens:
        graph.let_open("svc", "collection")
    await AgentVersionStore(graph).publish("org-1", "sa-bound", graph.nodes[AGENTS]["sa-bound"], published_by=None)
    graph.nodes[AGENTS]["sa-bound"]["serviceAccountUserId"] = account_now
    assert (await _delete(graph, "collection", monkeypatch))[0] == status


@pytest.mark.parametrize("created_by", [None, "k-gone", "k-removed", "k-elsewhere"])
@pytest.mark.parametrize("connector", ["personal", "limited", "team"])
async def test_an_agent_whose_owner_is_gone_holds_it_up(graph, monkeypatch, created_by: str | None, connector: str) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-removed", "userId": "u-removed", "orgId": "org-1", "isActive": False})
    graph.add_node(USERS_COLL, {"_key": "k-elsewhere", "userId": "u-elsewhere", "orgId": "org-2"})
    graph.nodes[AGENTS]["of-alice"]["createdBy"] = created_by
    _attach(graph, connector, "of-alice")
    assert await _delete(graph, connector, monkeypatch) == (
        409, IN_USE + "an agent you can't open. Its owner has to remove it from the agent first.")


@pytest.mark.parametrize("account", ["gone", "removed"])
@pytest.mark.parametrize(("connector", "status"), [("collection", 409), ("personal", 202)])
async def test_a_service_agent_whose_account_is_gone(graph, monkeypatch, account: str, connector: str, status: int) -> None:
    if account == "gone":
        del graph.nodes[USERS_COLL]["k-svc"]
    else:
        graph.nodes[USERS_COLL]["k-svc"]["isActive"] = False
    _attach(graph, connector, "sa-bound")
    assert (await _delete(graph, connector, monkeypatch))[0] == status


async def test_a_refusal_does_not_say_of_agents_nobody_looked_at_that_they_cannot_be_opened(graph, monkeypatch) -> None:
    names = [f"a{n}" for n in range(router._MAX_AGENTS_LOOKED_AT + 1)]
    for name in names:
        graph.add_agent(name, "bob" if name == names[-1] else "alice")
    _attach(graph, "team", *names)
    assert await _delete(graph, "team", monkeypatch) == (
        409, IN_USE + f"{len(names)} agents. It has to be removed from all of them first.")


@pytest.mark.parametrize(("method", "connector"), [
    ("check_connector_in_use", "personal"),
    ("get_document", "personal"),
    ("get_org_apps", "personal"),
    ("check_access", "personal"),
    ("get_user_connector_instances", "limited"),
    ("get_user_by_user_id", "team"),
    ("check_agent_permission", "team"),
])
async def test_a_check_that_cannot_be_made_refuses_the_delete(graph, monkeypatch, method: str, connector: str) -> None:
    _attach(graph, connector, "of-alice")
    graph.fail(method, GraphOutage("connection refused"))
    status, detail = await _delete(graph, connector, monkeypatch)
    assert status in (500, 503)
    assert "again" in detail
    assert "Agent" not in detail


async def test_published_versions_that_cannot_be_read_refuse_the_delete(graph, monkeypatch) -> None:
    _attach(graph, "collection", "sa-bound")
    graph.fail("get_nodes_by_filters", GraphOutage("connection refused"))
    status, detail = await _delete(graph, "collection", monkeypatch)
    assert status in (500, 503)
    assert "again" in detail


@pytest.mark.parametrize("connector", ["personal", "collection"])
async def test_a_connector_missing_from_the_organizations_list_keeps_every_agent(graph, monkeypatch, connector: str) -> None:
    _attach(graph, connector, "of-alice")
    graph.let_open("alice", connector)
    monkeypatch.setattr(graph, "get_org_apps", AsyncMock(return_value=[]))
    assert (await _delete(graph, connector, monkeypatch))[0] == 409


async def test_a_connector_that_does_not_exist_keeps_every_agent(graph) -> None:
    from app.modules.agents.knowledge_scope import agents_that_can_use

    agents: list[dict[str, Any]] = [{"id": "a", "name": "A", "createdBy": "k-alice"}]
    assert await agents_that_can_use(graph, "gone", agents, "org-1") == agents


async def test_each_owner_is_asked_once(graph) -> None:
    from app.modules.agents.knowledge_scope import agents_that_can_use

    agents = [{"id": str(n), "name": "A", "createdBy": "k-alice"} for n in range(5)]
    assert await agents_that_can_use(graph, "personal", agents, "org-1") == []
    assert len(graph.calls_to("check_access")) == 1
