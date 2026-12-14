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
from app.modules.agents.service.errors import ConcurrentSaveError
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

ALICE = AgentActor(user_key=user_key("alice"), user_id="u-alice", org_id="org-1")


class Deadlock(RuntimeError):
    """Stands in for Neo4j's `Neo.TransientError.Transaction.DeadlockDetected`."""

    log_error_class = "conflict"


class DeadlockingGraph(InMemoryGraph):
    """Aborts the first `deadlocks` edge deletes made inside a transaction with a deadlock.

    Like Neo4j, it calls a deadlock transient only where the transaction was a real one: with
    auto-commit writes the earlier statements already landed.
    """

    def __init__(self, deadlocks: int, **kwargs: Any) -> None:  # noqa: ANN401 - InMemoryGraph's options
        super().__init__(**kwargs)
        self.deadlocks_left = deadlocks
        self.deadlocks_raised = 0

    async def delete_all_edges_for_node(self, node_key: str, collection: str, transaction: str | None = None) -> int:
        if transaction is not None and self.deadlocks_left > 0:
            self.deadlocks_left -= 1
            self.deadlocks_raised += 1
            raise Deadlock(collection)
        return await super().delete_all_edges_for_node(node_key, collection, transaction)

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return isinstance(error, Deadlock) and self.opens_explicit_transaction(explicit)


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
    retries = [r for r in caplog.records if r.getMessage() == "agent.update.retry"]
    assert [(r.step, r.attempt) for r in retries] == [(field, 1)]  # type: ignore[attr-defined]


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


async def test_without_real_transactions_a_deadlock_is_not_retried() -> None:
    """Auto-commit writes (NEO4J_EXPLICIT_TRANSACTIONS=false) may have landed: running the step again could
    apply them twice, so the failure stands, as before."""
    graph = DeadlockingGraph(deadlocks=1, rollback_undoes_writes=False)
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
    begin = names.index("begin_transaction")
    assert names[begin + 1] == "update_node"
    assert graph.calls[begin + 1][1][:2] == ("private", AGENTS)
    assert AGENTS in graph.calls[begin][1][1]  # declared as written, as ArangoDB requires
    assert len(_linked(graph, edges)) == count
