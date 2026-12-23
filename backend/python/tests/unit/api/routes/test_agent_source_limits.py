"""A service agent searches with an access that is not its editor's. Of a source the editor cannot open, a save keeps the
limit, narrows it or removes the source; anything else is answered as a source that does not exist."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    USERS_COLL,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

CLOSED = ["gone", "kb-bob", "drive-bob", "drive-limited"]
SERVICE_AGENTS = ["sa", "sa-bound"]
STORED = {"records": ["f1", "f2"], "recordGroups": ["g1"]}
NOT_FOUND = (400, "Invalid request: Knowledge source(s) not found: <source>.")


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
def test_a_wider_limit_is_answered_as_a_source_that_does_not_exist(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str, sent: list[dict[str, Any]],
) -> None:
    graph.let_open("alice", "open-item")
    agent = _agent(graph, kind, source, STORED)

    assert _save(client, agent, source, *sent) == NOT_FOUND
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
    assert _save(client, agent, source, STORED) == NOT_FOUND


@pytest.mark.parametrize("source", CLOSED)
def test_a_first_limit_names_only_nodes_of_that_source_the_caller_can_open(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    for key, connector in (("inside", source), ("inside-closed", source), ("elsewhere", "drive-team")):
        graph.add_node("records", {"_key": key, "connectorId": connector, "orgId": "org-1"})
    graph.let_open("alice", "inside", "elsewhere")
    agent = _agent(graph, "sa-bound", source, {})

    for ids in (["inside-closed"], ["elsewhere"], ["made-up"], ["inside", "elsewhere"]):
        assert _save(client, agent, source, {"records": ids}) == NOT_FOUND
    assert _save(client, agent, source, {"recordGroups": ["inside"]}) == NOT_FOUND
    assert _save(client, agent, source, {"records": ["inside"]})[0] == 200
    assert _knowledge(graph, agent) == {source: {"records": ["inside"]}}


def test_a_source_attached_beside_it_does_not_lift_the_limit(client: TestClient, graph: InMemoryGraph) -> None:
    """An id that is itself a source of the agent is not read as a limit."""
    agent = _agent(graph, "sa-bound", "kb-bob", {"recordGroups": ["drive-team"]})
    knowledge = [{"connectorId": "kb-bob", "filters": {"recordGroups": ["drive-team"]}}, {"connectorId": "drive-team"}]

    response = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"knowledge": knowledge})

    assert (response.status_code, response.json()["detail"]) == (400, NOT_FOUND[1].replace("<source>", "kb-bob"))


@pytest.mark.parametrize("source", CLOSED)
def test_choosing_another_account_does_not_let_the_limit_be_widened(
    client: TestClient, graph: InMemoryGraph, source: str,
) -> None:
    graph.add_node(USERS_COLL, {"_key": "k-svc2", "userId": "u-svc2", "orgId": "org-1", "kind": "service", "isActive": True})
    agent = _agent(graph, "sa-bound", source, STORED)
    with patch("app.api.routes.agent._only_an_administrator_may_bind", new_callable=AsyncMock):
        assert _save(client, agent, source, {}, serviceAccountUserId="u-svc2") == NOT_FOUND
        assert _save(client, agent, source, STORED, serviceAccountUserId="u-svc2")[0] == 200


@pytest.mark.parametrize("kind", SERVICE_AGENTS)
@pytest.mark.parametrize("source", CLOSED)
def test_a_rollback_does_not_widen_the_limit_or_bring_the_source_back(
    client: TestClient, graph: InMemoryGraph, kind: str, source: str,
) -> None:
    agent = _agent(graph, kind, source, STORED)
    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "one"}).status_code == 200
    assert _save(client, agent, source, {"records": ["f1"]})[0] == 200

    assert _roll_back(client, agent, source, 1) == NOT_FOUND
    assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}

    assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={"instructions": "three"}).status_code == 200
    assert _roll_back(client, agent, source, 2)[0] == 201
    assert _knowledge(graph, agent) == {source: {"records": ["f1"]}}

    assert _save(client, agent, source)[0] == 200
    assert _roll_back(client, agent, source, 2) == NOT_FOUND
    assert _knowledge(graph, agent) == {}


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
