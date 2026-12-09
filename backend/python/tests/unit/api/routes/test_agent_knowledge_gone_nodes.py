"""An agent's knowledge scope, as ``GET /agent/{id}`` and ``GET /agent/`` answer it, leaves out the folders and files that are
in the trash or gone and the record groups deleted at their source. The saved agent keeps them, so a node restored from the
trash is back in the answer. A source whose every node is gone is left out whole: with an empty limit it would read as the
whole source."""

from __future__ import annotations

import copy
import json
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.agents.knowledge_scope import hide_gone_nodes
from tests.support.agent_routes import AGENTS, InMemoryGraph, as_user, make_client


def _limit(records: list[str], groups: list[str] = ()) -> dict[str, Any]:
    nodes = [{"id": i, "name": f"Title {i}", "nodeType": "folder"} for i in records]
    nodes += [{"id": i, "name": f"Title {i}", "nodeType": "recordGroup"} for i in groups]
    return {"records": list(records), "recordGroups": list(groups), "nodes": nodes}


SAVED = {
    "kbMixed": _limit(["live", "trashed", "missing"]),
    "kbAllTrashed": _limit(["trashed"]),
    "slack": _limit([], ["rg-live", "rg-gone", "rg-unknown"]),
}


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    knowledge = []
    for key, saved in SAVED.items():
        g.add_node("apps", {"_key": key, "name": f"Name {key}", "type": "KB", "scope": "team", "orgId": "org-1",
                            "createdBy": "u-alice", "isConfigured": True})
        entry = {"_key": f"k-{key}", "connectorId": key, "name": f"Name {key}", "displayName": f"Name {key}",
                 "type": "KB", "filters": json.dumps(saved), "filtersParsed": copy.deepcopy(saved)}
        g.add_node("agentKnowledge", entry)
        knowledge.append(entry)
    g.add_node("records", {"_key": "live", "orgId": "org-1"})
    g.add_node("records", {"_key": "trashed", "orgId": "org-1", "isDeleted": True})
    g.add_node("recordGroups", {"_key": "rg-live", "orgId": "org-1"})
    g.add_node("recordGroups", {"_key": "rg-gone", "orgId": "org-1", "isDeletedAtSource": True})
    g.add_agent("shared", "alice", share_with_org=True, knowledge=knowledge)
    for key in SAVED:
        g.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/shared", "_to": f"agentKnowledge/k-{key}"})
    return g


def _scope(knowledge: list[dict[str, Any]]) -> dict[str, tuple[list[str], list[str]]]:
    out = {}
    for k in knowledge:
        stored, parsed = json.loads(k["filters"]), k["filtersParsed"]
        assert stored == parsed
        assert [n["id"] for n in parsed["nodes"]] == parsed["records"] + parsed["recordGroups"]
        out[k["connectorId"]] = (parsed["records"], parsed["recordGroups"])
    return out


EXPECTED = {"kbMixed": (["live"], []), "slack": ([], ["rg-live", "rg-unknown"])}


def test_get_agent_leaves_out_the_nodes_that_are_gone_and_keeps_them_saved(graph: InMemoryGraph) -> None:
    client, _ = make_client(graph)
    response = client.get("/api/v1/agent/shared", headers=as_user("alice"))
    assert response.status_code == 200
    assert _scope(response.json()["agent"]["knowledge"]) == EXPECTED
    assert json.loads(graph.nodes["agentKnowledge"]["k-kbMixed"]["filters"]) == SAVED["kbMixed"]

    graph.nodes["records"]["trashed"]["isDeleted"] = False  # restored from the trash
    response = client.get("/api/v1/agent/shared", headers=as_user("alice"))
    assert _scope(response.json()["agent"]["knowledge"]) == {
        **EXPECTED, "kbMixed": (["live", "trashed"], []), "kbAllTrashed": (["trashed"], []),
    }


def test_the_agent_list_leaves_out_the_nodes_that_are_gone(graph: InMemoryGraph) -> None:
    client, _ = make_client(graph)
    response = client.get("/api/v1/agent/", headers=as_user("alice"))
    assert response.status_code == 200
    (agent,) = response.json()["agents"]
    assert _scope(agent["knowledge"]) == EXPECTED


@pytest.mark.asyncio
async def test_nodes_that_cannot_be_read_are_shown_as_saved() -> None:
    graph = AsyncMock()
    graph.get_records_by_record_ids.side_effect = RuntimeError("down")
    knowledge = [{"connectorId": "kb", "filtersParsed": copy.deepcopy(SAVED["kbAllTrashed"])}]
    before = copy.deepcopy(knowledge)
    await hide_gone_nodes(graph, [knowledge], "org-1", logging.getLogger("test"))
    assert knowledge == before


@pytest.mark.asyncio
async def test_no_read_is_made_for_sources_used_whole() -> None:
    graph = AsyncMock()
    knowledge = [{"connectorId": "kb", "filters": "{}"}, {"connectorId": "other"}]
    await hide_gone_nodes(graph, [knowledge], "org-1", logging.getLogger("test"))
    assert len(knowledge) == 2
    graph.get_records_by_record_ids.assert_not_awaited()
    graph.get_nodes_by_field_in.assert_not_awaited()
