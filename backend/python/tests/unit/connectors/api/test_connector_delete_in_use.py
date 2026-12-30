"""Which agents hold up the delete of a connector: those whose keeper can use it. The refusal names only the agents the
person deleting can open, and a check that cannot be made refuses the delete."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.agents.versions import AgentVersionStore
from app.connectors.api import router
from app.utils.store_deadline import store_timeout
from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    USERS_COLL,
    GraphOutage,
    InMemoryGraph,
    user_key,
)
from tests.unit.connectors.api.test_router_part2 import _make_request

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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
    meanwhile: Callable[[], object] | None = None,
) -> tuple[int, str]:
    """The answer of the delete, which is not started further than its checks: the first, and the one once the connector
    is marked. ``meanwhile`` runs in between."""
    app = graph.nodes["apps"][connector]
    request = _make_request(user_id=user, org_id="org-1", is_admin=is_admin)
    request.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(return_value=dict(app))
    async def mark(*_: object, recheck: Callable[[], Awaitable[None]], **__: object) -> bool:
        if meanwhile is not None:
            meanwhile()
        app["status"] = "DELETING"
        await recheck()
        return True

    started = AsyncMock(side_effect=mark)
    monkeypatch.setattr(router, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(router, "removal_audience", AsyncMock(return_value=[]))
    monkeypatch.setattr(router, "request_connector_delete", started)
    monkeypatch.setattr(router, "tell_of_removal", AsyncMock())
    try:
        response = await router.delete_connector_instance(connector, request, graph)
    except HTTPException as e:
        assert started.await_count == (meanwhile is not None)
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


async def test_a_team_connector_that_is_closed_for_now_counts_as_used(graph, monkeypatch) -> None:
    """Its limit then lets nobody in, but it is lifted again: the agents that name it are not told apart meanwhile."""
    graph.nodes["apps"]["team"].update(accessLimit="NONE", accessCheckPending=True)
    _attach(graph, "team", "of-alice")
    assert (await _delete(graph, "team", monkeypatch, user="u-carol", is_admin=True))[0] == 409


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
    await AgentVersionStore(graph).publish("org-1", "sa-bound", await graph.get_agent("sa-bound", "org-1"), published_by=None)
    graph.nodes[AGENTS]["sa-bound"]["serviceAccountUserId"] = account_now
    assert (await _delete(graph, "collection", monkeypatch))[0] == status


@pytest.mark.parametrize(("opens", "status"), [("svc", 409), ("other", 202)])
async def test_a_service_agent_holds_up_what_an_earlier_version_searches(graph, monkeypatch, opens: str, status: int) -> None:
    """A running chat and a schedule go by the version they were given, also after another was published."""
    graph.add_node(USERS_COLL, {"_key": "k-other", "userId": "u-other", "orgId": "org-1", "kind": "service"})
    graph.add_node(USERS_COLL, {"_key": "k-last", "userId": "u-last", "orgId": "org-1", "kind": "service"})
    _attach(graph, "collection", "sa-bound")
    if opens == "svc":
        graph.let_open("svc", "collection")
    agent, versions = graph.nodes[AGENTS]["sa-bound"], AgentVersionStore(graph)
    for account in ("u-svc", "u-last"):
        agent["serviceAccountUserId"] = account
        await versions.publish("org-1", "sa-bound", await graph.get_agent("sa-bound", "org-1"), published_by=None)
    assert (await _delete(graph, "collection", monkeypatch))[0] == status


CHANGED = "Cannot delete connector: the agents that use it, or who can open it, changed just now. Please try again."


@pytest.mark.parametrize("change", ["grant", "role", "member", "agent", "limit", "account", "sync", "nothing"])
async def test_a_change_between_the_check_and_the_mark_holds_up_the_delete(graph, monkeypatch, change: str) -> None:
    connector = "limited" if change == "limit" else "collection"
    _attach(graph, connector, "of-alice", "sa-bound")
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('dave')}", "_to": f"apps/{connector}", "type": "USER", "role": "READER"})
    graph.add_edge("userAppRelation", {
        "_from": f"{USERS_COLL}/{user_key('dave')}", "_to": f"apps/{connector}", "syncState": "NOT_STARTED", "lastSyncUpdate": 1})
    changes = {
        "grant": lambda: graph.add_edge(
            PERMISSION, {"_from": f"{USERS_COLL}/{user_key('alice')}", "_to": f"apps/{connector}", "type": "USER", "role": "READER"}),
        "role": lambda: next(e for e in graph.edges[PERMISSION] if e["_to"] == f"apps/{connector}").update(role="WRITER"),
        "member": lambda: graph.add_edge("userAppRelation", {"_from": f"{USERS_COLL}/{user_key('alice')}", "_to": f"apps/{connector}"}),
        "agent": lambda: _attach(graph, connector, "of-bob"),
        "limit": lambda: graph.nodes["apps"][connector].update(accessLimit="ORG"),
        "account": lambda: graph.nodes[AGENTS]["sa-bound"].update(serviceAccountUserId="u-other"),
        "sync": lambda: graph.edges["userAppRelation"][0].update(syncState="IN_PROGRESS", lastSyncUpdate=2),
        "nothing": lambda: None,
    }
    answer = await _delete(graph, connector, monkeypatch, meanwhile=changes[change])
    assert answer == ((202, "DELETING") if change in ("sync", "nothing") else (409, CHANGED))


async def test_the_first_agent_given_the_connector_after_the_check_holds_up_the_delete(graph, monkeypatch) -> None:
    assert await _delete(graph, "team", monkeypatch, meanwhile=lambda: _attach(graph, "team", "of-alice")) == (409, CHANGED)


@pytest.mark.parametrize("method", ["check_connector_in_use", "get_document", "get_edges_to_node"])
async def test_a_second_check_that_cannot_be_made_refuses_the_delete(graph, monkeypatch, method: str) -> None:
    _attach(graph, "personal", "of-alice")
    status, detail = await _delete(
        graph, "personal", monkeypatch, meanwhile=lambda: graph.fail(method, GraphOutage("connection refused")))
    assert status in (500, 503)
    assert "again" in detail


OFF = [{"adminOffAt": 1}, {"credentialsRevokedAt": 1}, {"configSaveOffAt": 1}]
TURN_IT_ON = (" The connector is turned off or signed out, so agents that can't use it count too. "
              "To leave those out, turn it on or sign in again, then try again.")


@pytest.mark.parametrize("off", OFF, ids=lambda off: next(iter(off)))
async def test_the_limit_of_a_team_connector_is_weighed_as_if_it_were_on(graph, monkeypatch, off: dict[str, int]) -> None:
    graph.nodes["apps"]["limited"].update(recordsWhenOff="hide", **off)
    _attach(graph, "limited", "of-alice", "sa-bound")
    assert (await _delete(graph, "limited", monkeypatch))[0] == 202

    graph.nodes["apps"]["limited"].update(status=None)
    _attach(graph, "limited", "of-bob")
    assert await _delete(graph, "limited", monkeypatch) == (
        409, IN_USE + "agent 'Agent of-bob'. Remove it from the agent first.")


@pytest.mark.parametrize("off", OFF, ids=lambda off: next(iter(off)))
@pytest.mark.parametrize("connector", ["personal", "collection"])
async def test_an_agent_holds_up_a_connector_when_who_can_use_it_cannot_be_told_while_it_is_off(
    graph, monkeypatch, connector: str, off: dict[str, int],
) -> None:
    """Its access checks admit nobody then, also not somebody who was given it and may use it once it is on again."""
    graph.nodes["apps"][connector].update(recordsWhenOff="hide", **off)
    _attach(graph, connector, "of-alice")
    assert await _delete(graph, connector, monkeypatch) == (
        409, IN_USE + "an agent you can't open. Its owner has to remove it from the agent first." + TURN_IT_ON)

    graph.nodes["apps"][connector].update(dict.fromkeys(off))
    assert (await _delete(graph, connector, monkeypatch))[0] == 202


async def test_a_service_agent_does_not_hold_up_a_personal_connector_that_is_off(graph, monkeypatch) -> None:
    graph.nodes["apps"]["personal"].update(recordsWhenOff="hide", adminOffAt=1)
    _attach(graph, "personal", "sa", "sa-bound")
    assert (await _delete(graph, "personal", monkeypatch))[0] == 202


@pytest.mark.parametrize("state", [
    {"status": "DELETING"}, {"recordsWhenOff": "hide", "adminOffAt": "yesterday"}, {"recordsWhenOff": "sometimes", "adminOffAt": 1},
], ids=["being deleted", "a marker that is not a number", "an unknown setting"])
async def test_every_agent_counts_when_the_state_of_the_connector_cannot_be_told(graph, state: dict[str, Any]) -> None:
    from app.modules.agents.knowledge_scope import agents_that_can_use

    graph.nodes["apps"]["limited"].update(state)
    agents: list[dict[str, Any]] = [{"id": "of-alice", "name": "A", "createdBy": "k-alice"}, {"id": "sa", "name": "S", "isServiceAccount": True}]
    assert await agents_that_can_use(graph, "limited", agents, "org-1") == agents


@pytest.mark.parametrize("meanwhile", [
    {"recordsWhenOff": "hide", "adminOffAt": 1}, {"status": "DELETING"}, {"status": None, "updatedAtTimestamp": 2}, {"status": "IDLE"},
], ids=["turned off", "being deleted", "marked and cleared again", "another status"])
async def test_a_connector_written_while_access_is_read_is_not_deleted(graph, monkeypatch, meanwhile: dict[str, Any]) -> None:
    asked = graph.check_access

    async def check_access(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - as the provider's
        graph.nodes["apps"]["personal"].update(meanwhile)
        return await asked(*args, **kwargs)

    monkeypatch.setattr(graph, "check_access", check_access)
    _attach(graph, "personal", "of-alice")
    assert await _delete(graph, "personal", monkeypatch) == (409, CHANGED)


@pytest.mark.parametrize("connector", ["personal", "limited"])
async def test_a_connector_that_is_off_but_keeps_its_records_is_asked_as_usual(graph, monkeypatch, connector: str) -> None:
    graph.nodes["apps"][connector].update(recordsWhenOff="keep", adminOffAt=1)
    _attach(graph, connector, "of-alice")
    assert (await _delete(graph, connector, monkeypatch))[0] == 202


async def test_a_version_without_the_collection_does_not_count(graph, monkeypatch) -> None:
    """The account of a version that never searched the collection says nothing about it."""
    graph.add_node(USERS_COLL, {"_key": "k-last", "userId": "u-last", "orgId": "org-1", "kind": "service"})
    graph.let_open("svc", "collection")
    agent, versions = graph.nodes[AGENTS]["sa-bound"], AgentVersionStore(graph)
    await versions.publish("org-1", "sa-bound", await graph.get_agent("sa-bound", "org-1"), published_by=None)
    agent["serviceAccountUserId"] = "u-last"
    _attach(graph, "collection", "sa-bound")
    assert (await _delete(graph, "collection", monkeypatch))[0] == 202


@pytest.mark.parametrize("is_admin", [False, True])
async def test_a_connector_that_is_being_deleted_is_gone_for_a_save(graph, is_admin: bool) -> None:
    from app.modules.agents.knowledge_scope import sources_not_open_to

    async def refused(connector: str) -> list[str]:
        return (await sources_not_open_to(graph, {connector: {}}, [], "u-bob", "k-bob", "org-1", is_admin=is_admin))[0]
    assert await refused("team") == []
    assert await refused("personal") == []
    for connector in ("team", "personal"):
        graph.nodes["apps"][connector]["status"] = "DELETING"
        assert await refused(connector) == [connector]


@pytest.mark.parametrize("created_by", [None, "k-gone", "k-elsewhere"])
@pytest.mark.parametrize("connector", ["personal", "limited", "team"])
async def test_an_agent_whose_owner_is_gone_holds_it_up(graph, monkeypatch, created_by: str | None, connector: str) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-elsewhere", "userId": "u-elsewhere", "orgId": "org-2"})
    graph.nodes[AGENTS]["of-alice"]["createdBy"] = created_by
    _attach(graph, connector, "of-alice")
    assert await _delete(graph, connector, monkeypatch) == (
        409, IN_USE + "an agent you can't open. Its owner has to remove it from the agent first.")


@pytest.mark.parametrize("connector", ["personal", "limited", "team", "collection"])
@pytest.mark.parametrize("off", [{"isActive": False}, {"isDisabled": True}], ids=lambda off: next(iter(off)))
@pytest.mark.parametrize("given", [False, True])
async def test_an_owner_who_was_removed_or_switched_off_is_asked_like_anybody_else(
    graph, monkeypatch, connector: str, off: dict[str, bool], given: bool,
) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-removed", "userId": "u-removed", "orgId": "org-1", **off})
    graph.nodes[AGENTS]["of-alice"]["createdBy"] = "k-removed"
    _attach(graph, connector, "of-alice")
    if given:
        graph.let_open("removed", connector)
    counts = connector == "team" or (given and connector in ("personal", "collection"))
    assert (await _delete(graph, connector, monkeypatch))[0] == (409 if counts else 202)


@pytest.mark.parametrize(("account", "given", "status"), [("gone", False, 409), ("removed", False, 202), ("removed", True, 409)])
async def test_a_service_agent_whose_account_is_gone_or_removed(graph, monkeypatch, account: str, given: bool, status: int) -> None:
    if account == "gone":
        del graph.nodes[USERS_COLL]["k-svc"]
    else:
        graph.nodes[USERS_COLL]["k-svc"]["isActive"] = False
    if given:
        graph.let_open("svc", "collection")
    _attach(graph, "collection", "sa-bound")
    _attach(graph, "personal", "sa-bound")
    assert (await _delete(graph, "collection", monkeypatch))[0] == status
    assert (await _delete(graph, "personal", monkeypatch))[0] == 202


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


async def test_a_busy_connector_is_answered_try_again(graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _make_request(user_id="u-bob", org_id="org-1", is_admin=False)
    request.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(return_value=dict(graph.nodes["apps"]["team"]))
    monkeypatch.setattr(router, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(router, "removal_audience", AsyncMock(return_value=[]))
    monkeypatch.setattr(router, "request_connector_delete", AsyncMock(side_effect=router.ConnectorBusyError("held")))
    with pytest.raises(HTTPException) as refused:
        await router.delete_connector_instance("team", request, graph)
    assert refused.value.status_code == 503 and refused.value.detail == router.CONNECTOR_BUSY
    gateway = Path(__file__).parents[5] / "nodejs/apps/src/libs/errors/reader-friendly.ts"
    for sentence in (router.CONNECTOR_BUSY, router.CONNECTOR_LEFT_MARKED):
        assert f"'{sentence}'," in gateway.read_text(encoding="utf-8")  # else the person reads a general sentence
    assert refused.value.headers == {"Retry-After": "30"}


async def test_every_statement_of_a_delete_request_has_a_limit() -> None:
    """Set by the route's first dependency, so it holds for the ones after it and the route itself."""
    app, seen = FastAPI(), []
    [route] = [r for r in router.router.routes if getattr(r, "endpoint", None) is router.delete_connector_instance]

    @app.delete("/", dependencies=[route.dependencies[0]])
    async def read() -> None:
        seen.append(store_timeout(None))

    async def ask() -> int:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return (await client.delete("/")).status_code

    assert await asyncio.create_task(ask()) == 200  # a task of its own, as the server gives each request
    assert seen == [router.REQUEST_WAIT_SECONDS]
    assert store_timeout(None) is None
