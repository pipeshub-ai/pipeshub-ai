"""A collection in a person's own agent is named only while they can open it: in ``GET /agent/{id}``, the agent list, a
published version, an export and the sources a chat turn names to the model. After that it is shown by its id, and the name
comes back with the access. Driven through the real routes over the in-memory graph (``tests/support/agent_routes.py``).
That the gate counts direct, team and organization grants on every store is
``tests/integration/graph_db/test_kb_direct_grant_role_real_backends.py``."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.agents.knowledge_scope import hide_closed_own_collections
from tests.support.agent_routes import (
    AGENTS,
    USERS,
    InMemoryGraph,
    as_user,
    make_client,
)

PERMISSION = "permission"
SAVED = {"records": ["r-1"], "nodes": [{"id": "r-1", "name": "Notes I chose", "nodeType": "record"}]}
PLACES = ["agent", "list", "version", "export", "chat"]


@pytest.fixture
def graph() -> InMemoryGraph:
    """Alice's own agent, shared with the org, on a collection she can open (``mine``), one she no longer can (``closed``,
    renamed since) and one of another organization (``foreign``)."""
    g = InMemoryGraph()
    for key, name, org in (("mine", "My notes", "org-1"), ("closed", "Renamed since", "org-1"), ("foreign", "Theirs", "org-2")):
        g.add_node("apps", {"_key": key, "name": name, "type": "KB", "scope": "personal", "orgId": org, "createdBy": "u-bob", "isActive": True})
        g.add_node("agentKnowledge", {"_key": f"k-{key}", "connectorId": key, "type": "KB", "filters": json.dumps(SAVED if key == "closed" else {})})
    g.add_node("records", {"_key": "r-1", "orgId": "org-1", "recordName": "Notes I chose", "isDeleted": False})
    listed = [g._named_source(k) for k in g.nodes["agentKnowledge"].values()]  # the list names its sources as the agent does
    g.add_agent("own", "alice", share_with_org=True, knowledge=listed)
    for key in ("mine", "closed", "foreign"):
        g.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/own", "_to": f"agentKnowledge/k-{key}"})
    _open(g, "mine")
    _open(g, "foreign")
    return g


def _open(graph: InMemoryGraph, key: str) -> None:
    graph.add_edge(PERMISSION, {"_from": "users/k-alice", "_to": f"apps/{key}", "type": "USER", "role": "READER"})


def _read(graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, place: str, viewer: str = "alice", role: str = "member") -> dict[str, str]:
    """The name of each source, by connector id, as ``viewer`` gets it in ``place``; an export has names only."""
    client, _ = make_client(graph, extra_users={viewer: {**USERS[viewer], "role": role}})
    headers = as_user(viewer)
    if place == "chat":
        calls: list[dict[str, Any]] = []

        def loop(query_info: dict, *_a: object, **_k: object) -> Any:  # noqa: ANN401 - an async iterator
            calls.append(query_info)

            async def gen() -> Any:  # noqa: ANN401
                if False:
                    yield ""
            return gen()

        monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", loop)
        monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", AsyncMock(return_value=(object(), {"isMultimodal": False, "provider": "openai"}, {})))
        everything = AsyncMock(return_value={"apps": [], "kb": ["mine", "closed", "foreign"]})
        monkeypatch.setattr("app.api.routes.agent._resolve_turn_filters", everything)
        client.post("/api/v1/agent/own/chat/stream", headers=headers, json={"query": "hi"})
        (query_info,) = calls
        knowledge = query_info["knowledge"]
    else:
        client.get("/api/v1/agent/own/versions", headers=headers)  # freezes the agent as version 1
        path = {"agent": "own", "list": "", "version": "own/versions/1", "export": "own/export"}[place]
        response = client.get(f"/api/v1/agent/{path}", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        if place == "export":
            return {name: name for name in (k["name"] for k in body["agent"]["knowledge"])}
        knowledge = {
            "agent": lambda: body["agent"]["knowledge"], "list": lambda: body["agents"][0]["knowledge"],
            "version": lambda: body["version"]["definition"]["knowledge"],
        }[place]()
    assert all(k["name"] == k["displayName"] for k in knowledge)
    return {k["connectorId"]: k["name"] for k in knowledge}


@pytest.mark.parametrize("role", ["member", "admin"])
@pytest.mark.parametrize("place", PLACES)
def test_a_closed_collection_in_ones_own_agent_is_shown_by_its_id(
    graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, place: str, role: str,
) -> None:
    names = _read(graph, monkeypatch, place, role=role)
    if place == "export":  # leaves out a source named by its id, as one that is gone
        assert set(names) == {"My notes"}
    else:
        assert names == {"mine": "My notes", "closed": "closed", "foreign": "foreign"}
    _open(graph, "closed")
    assert "Renamed since" in _read(graph, monkeypatch, place, role=role).values(), "the name is back with the access"


@pytest.mark.parametrize("place", PLACES)
def test_an_agent_somebody_else_made_is_shown_as_before(
    graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, place: str,
) -> None:
    assert {"My notes", "Renamed since"} <= set(_read(graph, monkeypatch, place, viewer="bob").values())
    assert not graph.calls_to("get_gated_apps")


@pytest.mark.parametrize("place", PLACES)
def test_a_failed_lookup_hides_the_names_and_the_agent_still_answers(
    graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, place: str,
) -> None:
    graph.fail("get_gated_apps")
    names = _read(graph, monkeypatch, place)
    assert not {"My notes", "Renamed since", "Theirs"} & set(names.values())


def test_saving_while_the_name_is_hidden_keeps_the_collection_and_its_choices(
    graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})  # the size check, not tested here
    client, _ = make_client(graph)
    knowledge = client.get("/api/v1/agent/own", headers=as_user("alice")).json()["agent"]["knowledge"]
    body = [{**k, "filters": json.loads(k["filters"])} for k in knowledge]
    saved = client.put("/api/v1/agent/own", headers=as_user("alice"), json={"name": "Edited", "knowledge": body})
    assert saved.status_code == 200, saved.text
    linked = {e["_to"].split("/", 1)[1] for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/own")}
    stored = {n["connectorId"]: n for k, n in graph.nodes["agentKnowledge"].items() if k in linked}
    assert set(stored) == {"mine", "closed", "foreign"}
    assert "name" not in stored["closed"] and "displayName" not in stored["closed"]
    filters = stored["closed"]["filters"]
    assert "Notes I chose" in (filters if isinstance(filters, str) else json.dumps(filters))
    _open(graph, "closed")
    assert _read(graph, monkeypatch, "agent")["closed"] == "Renamed since"


@pytest.mark.asyncio
async def test_one_lookup_covers_every_agent_and_none_is_made_without_an_own_collection() -> None:
    graph = AsyncMock()
    graph.get_gated_apps = AsyncMock(return_value=[{"_key": "a"}])
    log = logging.getLogger("t")

    def kb(key: str, kind: str = "KB") -> dict[str, str]:
        return {"connectorId": key, "type": kind, "name": "N", "displayName": "N"}
    await hide_closed_own_collections(graph, [("other", [kb("b")]), ("me", [kb("c", "SLACK")]), (None, [kb("d")])], "me", "org-1", log)
    graph.get_gated_apps.assert_not_awaited()
    first, second = [kb("a"), kb("b")], [kb("c")]
    await hide_closed_own_collections(graph, [("me", first), ("me", second)], "me", "org-1", log)
    graph.get_gated_apps.assert_awaited_once_with("me", "org-1")
    assert [k["name"] for k in first + second] == ["N", "b", "c"]
