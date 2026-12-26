"""A save that opens an agent to more people takes what they must not see off it first, and one that stops halfway leaves
the agent with fewer readers, never with more."""

import contextlib
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from tests.support.agent_routes import (
    AGENTS,
    FakeConfigService,
    InMemoryGraph,
    as_user,
    make_client,
)

SERVICE = "app.modules.agents.service.agent_service"
LINKS = {"toolsets": ("agentHasToolset", "agentToolsets/old"), "mcpServers": ("agentHasMcpServer", "agentMcpServers/old")}
OPENS = {"share": {"shareWithOrg": True}, "service-agent": {"isServiceAccount": True, "serviceAccountUserId": "svc", "shareWithOrg": True}}


def _graph() -> InMemoryGraph:
    graph = InMemoryGraph()
    graph.add_agent("private", "alice", description="before")
    graph.add_agent("shared", "alice", share_with_org=True)
    for collection, node in LINKS.values():
        graph.add_node(node.split("/")[0], {"_key": "old", "name": "own"})
        graph.add_edge(collection, {"_from": f"{AGENTS}/private", "_to": node})
    return graph


def _save(graph: InMemoryGraph, agent: str, body: dict[str, Any]) -> int:
    client, _ = make_client(graph, FakeConfigService({}))

    async def admin(*_a: object, **_k: object) -> CallerRole:
        return CallerRole(CallerRoleStatus.VALID, "admin")

    with contextlib.ExitStack() as patches:
        patches.enter_context(patch("app.api.routes.agent.fetch_caller_role", new=admin))
        patches.enter_context(patch(f"{SERVICE}._checked_service_account_binding", new=AsyncMock(return_value="svc")))
        patches.enter_context(patch(f"{SERVICE}._assert_service_account_knowledge", new=AsyncMock()))
        return client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body).status_code


def _links(graph: InMemoryGraph) -> set[str]:
    return {edge["_to"] for collection, _ in LINKS.values() for edge in graph.edges.get(collection, [])}


def _shared(graph: InMemoryGraph, agent: str) -> bool:
    return any(e["type"] == "ORG" and e["_to"] == f"{AGENTS}/{agent}" for e in graph.edges["permission"])


def _document(graph: InMemoryGraph) -> tuple[Any, bool]:
    doc = graph.nodes[AGENTS]["private"]
    return doc["description"], bool(doc.get("isServiceAccount"))


opens = pytest.mark.parametrize("opening", OPENS.values(), ids=OPENS)
REMOVE = {"toolsets": [], "mcpServers": [], "description": "after"}


@opens
def test_the_links_are_gone_when_the_agent_is_opened(opening: dict[str, Any]) -> None:
    graph, at_grant, at_document = _graph(), [], []
    write_edges, write_document = graph.batch_create_edges, graph.update_agent

    async def edges(rows: list[dict], collection: str, transaction: str | None = None) -> bool:
        if collection == "permission":
            at_grant.append(_links(graph))
        return await write_edges(rows, collection, transaction)

    async def document(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        at_document.append(_links(graph))
        return await write_document(*args, **kwargs)

    graph.batch_create_edges, graph.update_agent = edges, document  # type: ignore[method-assign]
    assert _save(graph, "private", {**REMOVE, **opening}) == 200
    assert at_grant == [set()] and at_document == [set()]
    assert _shared(graph, "private") and _document(graph) == ("after", "isServiceAccount" in opening)


@opens
@pytest.mark.parametrize("removed", LINKS)
def test_a_removal_that_fails_leaves_the_agent_as_it_was(opening: dict[str, Any], removed: str) -> None:
    graph = _graph()
    graph.fail("begin_transaction")
    assert _save(graph, "private", {removed: [], "description": "after", **opening}) >= 500
    assert not _shared(graph, "private")
    assert _links(graph) == {node for _, node in LINKS.values()} and _document(graph) == ("before", False)


@opens
def test_a_share_that_fails_leaves_the_agent_unshared(opening: dict[str, Any]) -> None:
    graph = _graph()
    graph.fail("batch_create_edges")
    assert _save(graph, "private", {**REMOVE, **opening}) >= 500
    assert not _shared(graph, "private")
    # One transaction writes all of a conversion, so its removals are undone with it.
    assert _links(graph) == ({node for _, node in LINKS.values()} if "isServiceAccount" in opening else set())
    assert _document(graph) == ("before", False), "saving again converts and shares it"


@opens
def test_a_document_that_fails_leaves_the_agent_unshared(opening: dict[str, Any]) -> None:
    graph = _graph()
    graph.fail("update_agent")
    assert _save(graph, "private", {**REMOVE, **opening}) >= 500
    assert not _shared(graph, "private") and _document(graph) == ("before", False)


def test_sharing_is_turned_off_before_anything_else_is_written() -> None:
    graph = _graph()
    graph.fail("update_agent")
    assert _save(graph, "shared", {"shareWithOrg": False, "description": "after"}) >= 500
    assert not _shared(graph, "shared")
