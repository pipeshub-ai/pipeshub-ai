"""A save that holds the agent is stored whole or not at all: when a write meets another one, when it fails or is
cancelled halfway, and when the agent was shared or unshared after the save read it."""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.agents.service import agent_service
from app.modules.agents.service.agent_service import AgentService
from app.modules.agents.service.errors import AgentChangedError
from app.modules.agents.service.models import AgentActor, AgentPatch
from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    GraphConflict,
    GraphOutage,
    InMemoryGraph,
    user_key,
)

if TYPE_CHECKING:
    from collections.abc import Callable

KEY = "one"
AGENT = f"{AGENTS}/{KEY}"
ORG_EDGE = {"_from": "organizations/org-1", "_to": AGENT, "type": "ORG", "role": "READER"}
# What a save names, its links and the nodes they lead to.
PARTS = {
    "toolsets": ("agentHasToolset", "agentToolsets"),
    "mcpServers": ("agentHasMcpServer", "agentMcpServers"),
    "knowledge": ("agentHasKnowledge", "agentKnowledge"),
}
EVERYTHING = {"name": "after", "toolsets": [], "mcpServers": [], "knowledge": []}


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_service, "_LOCK_DELAY_SECONDS", 0)


def _graph(*, shared: bool = False, **how: bool) -> InMemoryGraph:
    graph = InMemoryGraph(**how)
    graph.add_agent(KEY, "alice", share_with_org=shared)
    for links, nodes in PARTS.values():
        for key in ("a", "b"):
            graph.add_node(nodes, {"_key": key, "name": key, "connectorId": key, "filters": "{}"})
            graph.add_edge(links, {"_from": AGENT, "_to": f"{nodes}/{key}"})
    return graph


async def _save(graph: InMemoryGraph, body: dict[str, Any]) -> dict[str, Any]:
    service = AgentService(graph, MagicMock(), logging.getLogger("test.held"), admin_check=AsyncMock())
    return await service.update(AgentActor(user_key=user_key("alice"), user_id="u-alice", org_id="org-1"), KEY, AgentPatch.model_validate(body))


def _state(graph: InMemoryGraph) -> tuple[Any, Any]:
    return copy.deepcopy(graph.nodes), copy.deepcopy(graph.edges)


def _links(graph: InMemoryGraph, part: str) -> set[str]:
    return {e["_to"].split("/")[1] for e in graph.edges_from(PARTS[part][0], AGENT)}


def _org_edges(graph: InMemoryGraph) -> int:
    return sum(e["type"] == "ORG" for e in graph.edges_to(PERMISSION, AGENT))


def _raise_in(graph: InMemoryGraph, method: str, collection: str, error: BaseException, *, times: int, after: int = 0) -> None:
    """``method`` raises ``error`` on ``collection``, ``times`` times, once ``after`` calls went through."""
    real, seen = getattr(graph, method), []

    async def call(first: Any, second: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - the provider's arguments
        if second == collection:
            seen.append(1)
            if after < len(seen) <= after + times:
                raise error
        return await real(first, second, *args, **kwargs)
    setattr(graph, method, call)


def _before_the_save_holds_the_agent(graph: InMemoryGraph, change: Callable[[], object], *, always: bool = False) -> None:
    real, left = graph.begin_transaction, [change]

    async def begin(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401 - the provider's arguments
        if left:
            (left[0] if always else left.pop())()
        return await real(*args, **kwargs)
    graph.begin_transaction = begin  # type: ignore[method-assign]


share = pytest.mark.parametrize(("shared", "method"), [(False, "batch_create_edges"), (True, "batch_delete_edges")], ids=["share", "unshare"])


@share
async def test_a_save_whose_share_meets_another_write_starts_again(shared: bool, method: str) -> None:
    graph = _graph(shared=shared)
    _raise_in(graph, method, PERMISSION, GraphConflict("met another write"), times=2)
    await _save(graph, {**EVERYTHING, "shareWithOrg": not shared})
    assert _org_edges(graph) == (not shared) and graph.nodes[AGENTS][KEY]["name"] == "after"
    assert [_links(graph, part) for part in PARTS] == [set(), set(), set()]
    assert (len(graph.rolled_back), len(graph.committed)) == (2, 1)


# Each part of a save, by the writes that take its old set off and put the new one on.
WRITES = [
    ("delete_all_edges_for_node", "agentHasToolset"), ("batch_create_edges", "agentHasToolset"), ("delete_nodes", "agentToolsets"),
    ("delete_all_edges_for_node", "agentHasMcpServer"), ("delete_nodes", "agentMcpServers"),
    ("batch_upsert_nodes", "agentKnowledge"), ("batch_create_edges", "agentHasKnowledge"), ("delete_nodes", "agentKnowledge"),
    ("delete_all_edges_for_node", "agentHasSkill"),
]


@pytest.mark.parametrize(("method", "collection"), WRITES, ids=[f"{m}-{c}" for m, c in WRITES])
async def test_a_part_of_a_save_that_meets_another_write_reaches_the_restart_as_the_stores_own_error(method: str, collection: str) -> None:
    graph = _graph()
    graph.add_apps("new")
    _raise_in(graph, method, collection, GraphConflict("met another write"), times=1)
    body = {
        "name": "after", "toolsets": [{"name": "slack", "tools": [{"name": "send"}]}], "mcpServers": [], "skills": [],
        "knowledge": [{"connectorId": "new", "filters": {}}],
    }
    sent = copy.deepcopy(body)
    await _save(graph, body)
    assert body == sent
    assert [len(_links(graph, part)) for part in PARTS] == [1, 0, 1] and not _links(graph, "knowledge") & {"a", "b"}
    assert (len(graph.rolled_back), len(graph.committed)) == (1, 1)


@share
async def test_a_save_whose_share_keeps_meeting_other_writes_is_refused_and_stores_nothing(shared: bool, method: str) -> None:
    graph = _graph(shared=shared)
    before = _state(graph)
    _raise_in(graph, method, PERMISSION, GraphConflict("met another write"), times=100)
    with pytest.raises(AgentChangedError):
        await _save(graph, {**EVERYTHING, "shareWithOrg": not shared})
    assert _state(graph) == before and not graph.committed


async def test_a_save_that_meets_another_write_does_not_start_again_where_a_rollback_undoes_nothing() -> None:
    graph = _graph(rollback_undoes_writes=False, honours_explicit=False)
    _raise_in(graph, "batch_create_edges", PERMISSION, GraphConflict("met another write"), times=1)
    with pytest.raises(GraphConflict):
        await _save(graph, {"knowledge": [], "shareWithOrg": True})
    assert len(graph.explicit_requests) == 1


async def test_a_save_whose_commit_meets_another_write_starts_again_and_confirms_the_tools_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _graph(shared=True)
    graph.nodes[AGENTS][KEY]["isServiceAccount"] = True
    confirm = AsyncMock()
    monkeypatch.setattr(agent_service, "confirm_agent_tools", confirm)
    monkeypatch.setattr(agent_service, "agent_credentials_admin_only", lambda: True)
    commit, left = graph.commit_transaction, [GraphConflict("met another write")]

    async def refused_once(transaction: str) -> None:
        if left:
            assert not confirm.await_count
            raise left.pop()
        await commit(transaction)
    graph.commit_transaction = refused_once  # type: ignore[method-assign]
    answer = await _save(graph, {"toolsets": []})
    assert answer["toolsConfirmed"] is True and confirm.await_count == 1
    assert _links(graph, "toolsets") == set() and (len(graph.rolled_back), len(graph.committed)) == (1, 1)


def _limit_the_source(graph: InMemoryGraph) -> None:
    graph.nodes["agentKnowledge"]["a"]["filters"] = '{"records": ["r"]}'


CHANGES: dict[str, Callable[[InMemoryGraph], None]] = {
    "source": _limit_the_source,
    "account": lambda graph: graph.nodes[AGENTS][KEY].update(serviceAccountUserId="other"),
    "tools": lambda graph: graph.edges["agentHasToolset"].pop(),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
async def test_what_another_save_stored_while_this_one_waited_to_start_again_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[InMemoryGraph], None],
) -> None:
    graph, stored = _graph(shared=True), []
    graph.nodes[AGENTS][KEY]["isServiceAccount"] = True
    _raise_in(graph, "delete_nodes", "agentKnowledge", GraphConflict("met another write"), times=1)

    async def another_save(_seconds: float) -> None:
        change(graph)
        stored.append(_state(graph))
    monkeypatch.setattr(agent_service.asyncio, "sleep", another_save)
    with pytest.raises(AgentChangedError):
        await _save(graph, {"knowledge": [], "toolsets": []})
    assert [_state(graph)] == stored and not graph.committed


async def test_an_agent_turned_into_a_service_agent_while_a_save_waited_to_start_again_is_not_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _graph()
    _raise_in(graph, "delete_nodes", "agentKnowledge", GraphConflict("met another write"), times=1)

    async def another_save(_seconds: float) -> None:
        graph.nodes[AGENTS][KEY]["isServiceAccount"] = True
    monkeypatch.setattr(agent_service.asyncio, "sleep", another_save)
    with pytest.raises(AgentChangedError):
        await _save(graph, {"knowledge": []})
    assert _links(graph, "knowledge") == {"a", "b"} and not graph.committed


@pytest.mark.parametrize("part", PARTS)
async def test_a_failed_save_that_was_undone_removes_nothing_afterwards(part: str) -> None:
    graph = _graph()
    links, nodes = PARTS[part]
    # The first old link is gone when the second fails; the rollback gives it back, and then another request removes it.
    _raise_in(graph, "delete_all_edges_for_node", links, GraphOutage("store down"), times=1, after=1)
    rollback = graph.rollback_transaction

    async def then_another_request(transaction: str) -> None:
        await rollback(transaction)
        graph.edges[links] = [e for e in graph.edges[links] if e["_to"] != f"{nodes}/a"]
    graph.rollback_transaction = then_another_request  # type: ignore[method-assign]
    with pytest.raises(GraphOutage):
        await _save(graph, EVERYTHING)
    assert _links(graph, part) == {"b"} and "b" in graph.nodes[nodes]


@pytest.mark.parametrize("part", ["toolsets", "knowledge"])
async def test_a_cancelled_save_is_undone_once(part: str) -> None:
    graph = _graph()
    before = _state(graph)
    _raise_in(graph, "delete_all_edges_for_node", PARTS[part][0], asyncio.CancelledError(), times=1, after=1)
    with pytest.raises(asyncio.CancelledError):
        await _save(graph, EVERYTHING)
    assert _state(graph) == before
    assert (len(graph.rolled_back), len(graph.committed)) == (1, 0)


@pytest.mark.parametrize("wanted", [True, False], ids=["share", "unshare"])
async def test_the_share_a_save_names_is_what_is_stored_when_it_changed_meanwhile(wanted: bool) -> None:
    graph = _graph(shared=wanted)      # as the save reads it, there is nothing to change

    def the_other_way() -> None:
        graph.edges[PERMISSION] = [e for e in graph.edges[PERMISSION] if e["type"] != "ORG"]
        if not wanted:
            graph.add_edge(PERMISSION, ORG_EDGE)
    _before_the_save_holds_the_agent(graph, the_other_way)
    await _save(graph, {"knowledge": [], "shareWithOrg": wanted})
    assert _org_edges(graph) == wanted


async def test_a_save_of_an_agent_whose_share_keeps_changing_is_refused_and_stores_nothing() -> None:
    graph = _graph()

    def toggle() -> None:
        others = [e for e in graph.edges[PERMISSION] if e["type"] != "ORG"]
        graph.edges[PERMISSION] = others if len(others) < len(graph.edges[PERMISSION]) else [*others, ORG_EDGE]
    _before_the_save_holds_the_agent(graph, toggle, always=True)
    with pytest.raises(AgentChangedError):
        await _save(graph, EVERYTHING)
    assert graph.nodes[AGENTS][KEY]["name"] != "after" and [_links(graph, part) for part in PARTS] == [{"a", "b"}] * 3
    assert not graph.committed


@pytest.mark.parametrize(("body", "method", "collection"), [
    ({"toolsets": []}, "delete_all_edges_for_node", "agentHasToolset"),
    ({"toolsets": [{"name": "slack", "tools": [{"name": "send"}]}]}, "batch_create_edges", "agentHasToolset"),
    ({"mcpServers": []}, "delete_nodes", "agentMcpServers"),
    ({"toolsets": [], "shareWithOrg": True}, "batch_create_edges", PERMISSION),
], ids=["tools removed", "tools added", "MCP servers removed", "tools and share"])
@pytest.mark.parametrize("times", [1, 100], ids=["once", "always"])
async def test_a_change_of_tools_alone_starts_again_too(body: dict[str, Any], method: str, collection: str, times: int) -> None:
    graph = _graph()
    before = _state(graph)
    _raise_in(graph, method, collection, GraphConflict("met another write"), times=times)
    if times == 1:
        await _save(graph, body)
        assert (len(graph.rolled_back), len(graph.committed)) == (1, 1) and _org_edges(graph) == bool(body.get("shareWithOrg"))
        assert not _links(graph, "toolsets" if "toolsets" in body else "mcpServers") & {"a", "b"}
        return
    with pytest.raises(AgentChangedError):
        await _save(graph, body)
    assert _state(graph) == before and not graph.committed
