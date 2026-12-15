"""`AgentService.update` when its transaction loses a deadlock to another save of the same agent.

Two saves of one agent replace the same links at once, so the graph aborts one of their transactions
(Neo4j `DeadlockDetected`). The aborted step rolled back whole, so it is run again; a conflict that
outlasts the attempts answers 409, and nothing else is retried.
"""

import logging
from typing import Any

import pytest

from app.modules.agents.service import agent_service
from app.modules.agents.service.agent_service import AgentService
from app.modules.agents.service.errors import AgentNotFoundError, ConcurrentSaveError
from app.modules.agents.service.models import AgentActor, AgentPatch
from tests.support.agent_routes import (
    AGENTS,
    FakeConfigService,
    GraphOutage,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)
from tests.support.log_capture import logged_line

ALICE = AgentActor(user_key=user_key("alice"), user_id="u-alice", org_id="org-1")


class Deadlock(RuntimeError):
    """Stands in for Neo4j's `Neo.TransientError.Transaction.DeadlockDetected`."""

    log_error_class = "conflict"


class Unavailable(RuntimeError):
    """Stands in for Neo4j's `Neo.TransientError.General.DatabaseUnavailable`: transient, but no collision."""


class DeadlockingGraph(InMemoryGraph):
    """Aborts the first `deadlocks` edge deletes, and the first `agent_deadlocks` agent writes, made inside a
    transaction with a deadlock.

    Like Neo4j, it calls a deadlock transient only where the transaction was a real one: with
    auto-commit writes the earlier statements already landed.
    """

    def __init__(self, deadlocks: int, *, agent_deadlocks: int = 0, **kwargs: Any) -> None:  # noqa: ANN401 - InMemoryGraph's options
        super().__init__(**kwargs)
        self.deadlocks_left = deadlocks
        self.agent_deadlocks_left = agent_deadlocks
        self.deadlocks_raised = 0

    async def update_node(self, key: str, collection: str, updates: dict, transaction: str | None = None) -> bool:
        if transaction is not None and collection == AGENTS and self.agent_deadlocks_left > 0:
            self.agent_deadlocks_left -= 1
            self.deadlocks_raised += 1
            raise Deadlock(collection)
        return await super().update_node(key, collection, updates, transaction)

    async def delete_all_edges_for_node(self, node_key: str, collection: str, transaction: str | None = None) -> int:
        if transaction is not None and self.deadlocks_left > 0:
            self.deadlocks_left -= 1
            self.deadlocks_raised += 1
            raise Deadlock(collection)
        return await super().delete_all_edges_for_node(node_key, collection, transaction)

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return isinstance(error, (Deadlock, Unavailable)) and self.opens_explicit_transaction(explicit)

    def is_write_conflict(self, error: BaseException) -> bool:
        return isinstance(error, Deadlock)


def _seed(graph: InMemoryGraph) -> None:
    graph.add_agent("private", "alice")
    graph.add_apps("c-old", "c1")
    graph.add_node("agentToolsets", {"_key": "ts-old", "name": "jira"})
    graph.add_node("agentTools", {"_key": "tool-old", "name": "search", "fullName": "jira.search"})
    graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/private", "_to": "agentToolsets/ts-old"})
    graph.add_edge("toolsetHasTool", {"_from": "agentToolsets/ts-old", "_to": "agentTools/tool-old"})
    graph.add_node("agentMcpServers", {"_key": "mcp-old", "instanceId": "old"})
    graph.add_edge("agentHasMcpServer", {"_from": f"{AGENTS}/private", "_to": "agentMcpServers/mcp-old"})
    graph.add_node("agentKnowledge", {"_key": "k-old", "connectorId": "c-old", "filters": "{}"})
    graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/k-old"})
    graph.add_edge("agentHasSkill", {"_from": f"{AGENTS}/private", "_to": "agentSkills/org-1_mine", "skillName": "mine", "toGeneration": 1})


# (field, body, the edge collection from the agent, how many links it ends with)
STEPS = [
    ("toolsets", {"toolsets": [{"name": "slack", "tools": [{"name": "send"}]}]}, "agentHasToolset", 1),
    ("mcpServers", {"mcpServers": []}, "agentHasMcpServer", 0),
    ("knowledge", {"knowledge": [{"connectorId": "c1"}]}, "agentHasKnowledge", 1),
    ("skills", {"skills": []}, "agentHasSkill", 0),
]


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_service, "_REPLACE_BASE_DELAY_S", 0.0)


def _service(graph: InMemoryGraph) -> AgentService:
    return AgentService(graph, FakeConfigService(), logging.getLogger("test"))  # type: ignore[arg-type]


def _linked(graph: InMemoryGraph, edges: str) -> list[str]:
    return [edge["_to"] for edge in graph.edges_from(edges, f"{AGENTS}/private")]


@pytest.mark.parametrize(("field", "body", "edges", "count"), STEPS, ids=[s[0] for s in STEPS])
async def test_a_step_that_lost_a_deadlock_is_run_again_and_saves(
    field: str, body: dict[str, Any], edges: str, count: int, caplog: pytest.LogCaptureFixture,
) -> None:
    graph = DeadlockingGraph(deadlocks=1)
    _seed(graph)

    with caplog.at_level(logging.WARNING, logger="test"):
        result = await _service(graph).update(ALICE, "private", AgentPatch.model_validate(body))

    assert result["status"] == "success"
    assert graph.deadlocks_raised == 1
    assert len(graph.rolled_back) == 1
    linked = _linked(graph, edges)
    assert len(linked) == count
    assert not any(target.endswith(("/ts-old", "/mcp-old", "/k-old", "/org-1_mine")) for target in linked)
    retry = logged_line(caplog.records, logging.WARNING, "agent.update.retry")
    assert (retry.step, retry.attempt) == (field, 1)  # type: ignore[attr-defined]


async def test_the_rerun_replaces_the_links_once() -> None:
    """The first attempt's new toolset rolled back with it: the agent ends with one copy, not two."""
    graph = DeadlockingGraph(deadlocks=2)
    _seed(graph)

    await _service(graph).update(ALICE, "private", AgentPatch.model_validate(STEPS[0][1]))

    linked = _linked(graph, "agentHasToolset")
    assert len(linked) == 1
    assert [graph.nodes["agentToolsets"][t.split("/", 1)[1]]["name"] for t in linked] == ["slack"]
    assert set(graph.nodes["agentToolsets"]) == {linked[0].split("/", 1)[1]}


async def test_a_deadlock_that_outlasts_the_attempts_is_a_conflict_and_keeps_the_old_links() -> None:
    graph = DeadlockingGraph(deadlocks=100)
    _seed(graph)

    with pytest.raises(ConcurrentSaveError) as raised:
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate(STEPS[0][1]))

    assert raised.value.status_code == 409
    assert isinstance(raised.value.__cause__, Deadlock)
    assert graph.deadlocks_raised == agent_service._REPLACE_ATTEMPTS
    assert _linked(graph, "agentHasToolset") == ["agentToolsets/ts-old"]


async def test_an_outage_is_not_retried() -> None:
    graph = DeadlockingGraph(deadlocks=0)
    _seed(graph)
    graph.fail("delete_nodes")

    with pytest.raises(GraphOutage):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate({"toolsets": []}))

    assert len(graph.rolled_back) == 1


async def test_a_store_that_cannot_answer_keeps_its_own_error() -> None:
    """Neo4j calls an unavailable database transient too: that is no one else's save, so no retry and no 409."""
    class Down(DeadlockingGraph):
        async def delete_all_edges_for_node(self, node_key: str, collection: str, transaction: str | None = None) -> int:
            self.deadlocks_raised += 1
            raise Unavailable(collection)

    graph = Down(deadlocks=0)
    _seed(graph)

    with pytest.raises(Unavailable):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate(STEPS[0][1]))

    assert len(graph.explicit_requests) == 2  # the document, then the toolsets step once: no re-run
    assert _linked(graph, "agentHasToolset") == ["agentToolsets/ts-old"]


async def test_without_real_transactions_a_deadlock_is_not_retried() -> None:
    """Where even a requested transaction auto-commits (NEO4J_CREATE_TRANSACTIONS=false), the failed step's
    writes may have landed: running it again could apply them twice, so the failure stands, as before."""
    graph = DeadlockingGraph(deadlocks=1, rollback_undoes_writes=False, honours_explicit=False)
    _seed(graph)

    with pytest.raises(Deadlock):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate(STEPS[0][1]))

    assert graph.deadlocks_raised == 1


def test_the_route_answers_409_when_the_conflict_outlasts_the_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_service, "_REPLACE_BASE_DELAY_S", 0.0)
    graph = DeadlockingGraph(deadlocks=100)
    _seed(graph)
    client, _ = make_client(graph)

    response = client.put("/api/v1/agent/private", json=STEPS[0][1], headers=as_user("alice"))

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Someone else saved this agent at the same moment.")


def test_the_route_saves_after_one_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_service, "_REPLACE_BASE_DELAY_S", 0.0)
    graph = DeadlockingGraph(deadlocks=1)
    _seed(graph)
    client, _ = make_client(graph)

    response = client.put("/api/v1/agent/private", json=STEPS[0][1], headers=as_user("alice"))

    assert response.status_code == 200
    assert len(_linked(graph, "agentHasToolset")) == 1


@pytest.mark.parametrize(("field", "body", "edges", "count"), STEPS, ids=[s[0] for s in STEPS])
async def test_each_step_writes_the_agent_before_it_reads_the_links_it_replaces(
    field: str, body: dict[str, Any], edges: str, count: int,
) -> None:
    """Two saves at once both read the same old links and each kept its own new set; the agent write first makes
    the second wait for (or conflict with) the first, so it reads what the first one wrote."""
    graph = DeadlockingGraph(deadlocks=0)
    _seed(graph)

    await _service(graph).update(ALICE, "private", AgentPatch.model_validate(body))

    names = [name for name, *_ in graph.calls]
    begins = [i for i, name in enumerate(names) if name == "begin_transaction"]
    assert len(begins) == 2  # the agent document, then the step
    for begin in begins:
        assert names[begin + 1] == "update_node"
        assert graph.calls[begin + 1][1][:2] == ("private", AGENTS)
        assert AGENTS in graph.calls[begin][1][1]  # declared as written, as ArangoDB requires
    assert len(_linked(graph, edges)) == count


async def test_every_transaction_of_a_save_asks_for_a_real_one() -> None:
    """The agent write holds its lock only inside a real transaction, even where NEO4J_EXPLICIT_TRANSACTIONS is off."""
    graph = DeadlockingGraph(deadlocks=0)
    _seed(graph)

    await _service(graph).update(ALICE, "private", AgentPatch.model_validate({
        "name": "All", "shareWithOrg": True, "toolsets": [], "mcpServers": [], "knowledge": [], "skills": [],
    }))

    assert graph.explicit_requests == [True] * 6


async def test_the_document_write_that_lost_a_deadlock_is_run_again() -> None:
    graph = DeadlockingGraph(deadlocks=0, agent_deadlocks=1)
    _seed(graph)

    await _service(graph).update(ALICE, "private", AgentPatch.model_validate({"name": "Renamed"}))

    assert graph.deadlocks_raised == 1
    assert graph.nodes[AGENTS]["private"]["name"] == "Renamed"


def test_a_document_write_that_keeps_losing_answers_409() -> None:
    graph = DeadlockingGraph(deadlocks=0, agent_deadlocks=100)
    _seed(graph)
    client, _ = make_client(graph)

    response = client.put("/api/v1/agent/private", json={"name": "Renamed"}, headers=as_user("alice"))

    assert response.status_code == 409
    assert graph.nodes[AGENTS]["private"]["name"] != "Renamed"


async def test_an_agent_removed_during_the_save_is_not_found_and_nothing_is_replaced() -> None:
    """A purge between the checks and the write: the agent write matches no row, so the save stops there."""
    class Purged(DeadlockingGraph):
        async def update_node(self, key: str, collection: str, updates: dict, transaction: str | None = None) -> bool:
            if transaction is not None and collection == AGENTS:
                return False
            return await super().update_node(key, collection, updates, transaction)

    graph = Purged(deadlocks=0)
    _seed(graph)

    with pytest.raises(AgentNotFoundError):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate({"toolsets": []}))

    assert _linked(graph, "agentHasToolset") == ["agentToolsets/ts-old"]


class Gone(Exception):
    """Stands in for ArangoDB's answer to a write to a missing document (HTTP 404, errorNum 1202)."""


async def test_an_agent_removed_during_the_save_on_a_store_that_raises_is_not_found() -> None:
    """ArangoDB raises where the other stores answer False: the agent is gone, so the save is still a 404."""
    class Purged(DeadlockingGraph):
        async def update_node(self, key: str, collection: str, updates: dict, transaction: str | None = None) -> bool:
            if transaction is not None and collection == AGENTS:
                self.nodes[AGENTS].pop(key, None)
                raise Gone(key)
            return await super().update_node(key, collection, updates, transaction)

    graph = Purged(deadlocks=0)
    _seed(graph)

    with pytest.raises(AgentNotFoundError):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate({"toolsets": []}))

    assert _linked(graph, "agentHasToolset") == ["agentToolsets/ts-old"]


async def test_a_failed_agent_write_on_an_agent_that_is_there_keeps_its_error() -> None:
    class Refuses(DeadlockingGraph):
        async def update_node(self, key: str, collection: str, updates: dict, transaction: str | None = None) -> bool:
            if transaction is not None and collection == AGENTS:
                raise Gone(key)
            return await super().update_node(key, collection, updates, transaction)

    graph = Refuses(deadlocks=0)
    _seed(graph)

    with pytest.raises(Gone):
        await _service(graph).update(ALICE, "private", AgentPatch.model_validate({"toolsets": []}))
