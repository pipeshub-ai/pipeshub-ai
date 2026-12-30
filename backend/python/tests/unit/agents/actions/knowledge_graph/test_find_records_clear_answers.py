"""``find_records`` says what a figure leaves out and why a call finds nothing, asked through the tool over an in-memory
graph (``record_query_conformance/graph.py``) with the real engine and access check.

Every answer is also asked in a world without the records the asker cannot open: it must be the same to the letter."""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.record_query import policy
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

ASSIGNED = "ASSIGNED_TO"
MEMBERS = {"ann": "Ann Lee", "bob": "Bob Ray"}


class Graph(WorkGraph):
    """The graph with the organisation's members beside its records."""

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        return [{"id": i, "collection": "users", "name": MEMBERS[i], "email": f"{i}@acme.example"} for i in ids if i in MEMBERS]


class Asker:
    """The tool as one person asks it over ``graph``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **state: Any) -> None:  # noqa: ANN401
        monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        self.access = AsyncMock(return_value=context("tracker"))
        monkeypatch.setattr(op, "load_entity_access_context", self.access)
        self.state = {
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True), **state,
        }

    async def once(self, graph: Graph, **args: Any) -> tuple[bool, str]:  # noqa: ANN401
        return await op.execute_find_records({**self.state, "graph_provider": graph}, **copy.deepcopy(args))

    async def __call__(self, graph: Graph, *where: dict[str, Any], **args: Any) -> str:  # noqa: ANN401
        """The answer, which must not change by a letter when what the asker cannot open is not there at all."""
        ok, text = await self.once(graph, where=list(where), **args)
        assert (ok, text) == await self.once(without_hidden(graph), where=list(where), **args)
        return text


def without_hidden(graph: Graph) -> Graph:
    left = copy.deepcopy(graph)
    left.nodes = {i: n for i, n in left.nodes.items() if i in left.readable}
    left.children = [(p, c) for p, c in left.children if {p, c} <= left.nodes.keys()]
    left.links = [(a, b, r) for a, b, r in left.links if {a, b} <= left.nodes.keys()]
    return left


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Asker:
    return Asker(monkeypatch)


def field(name: str, *values: str) -> dict[str, Any]:
    return {"field": name, "in": list(values)}


class TestOpenIsMoreThanTheStateOpen:
    """People call all that is not done "open"; a source that tells whether work has started stores nothing as ``open``."""

    @staticmethod
    def tracker(*, stored_open: int = 0) -> Graph:
        g = Graph()
        for state, n in (("not_started", 3), ("in_progress", 2), ("done", 4), ("open", stored_open)):
            for i in range(n):
                g.add(Node(f"{state}-{i}", f"{state} {i}", state=state, people=[(ASSIGNED, "ann" if i else "bob")]))
        g.add(Node("hidden", "not for the asker", state="not_started", people=[(ASSIGNED, "ann")]), readable=False)
        return g

    async def test_open_alone_says_how_many_are_in_the_other_two_states(self, ask: Asker) -> None:
        lines = (await ask(self.tracker(), field("state_category", "open"), limit=0)).splitlines()
        assert lines[1] == "Total: 0 matching records you can open (exact)"
        assert lines[2] == policy.OPEN_LEFT_OUT.format(counts="3 not_started, 2 in_progress")

    async def test_a_total_that_is_not_zero_says_it_too(self, ask: Asker) -> None:
        text = await ask(self.tracker(stored_open=5), field("state_category", "open", "in_progress"))
        assert text.splitlines()[:2] == ["Total: 7 matching records you can open (exact)",
                                         policy.OPEN_LEFT_OUT.format(counts="3 not_started")]

    async def test_the_two_that_other_trackers_use_leave_out_what_is_only_open(self, ask: Asker) -> None:
        text = await ask(self.tracker(stored_open=5), field("state_category", "not_started", "in_progress"))
        assert policy.OPEN_LEFT_OUT.format(counts="5 open") in text.splitlines()

    async def test_the_count_keeps_to_the_other_conditions(self, ask: Asker) -> None:
        text = await ask(self.tracker(), field("state_category", "open"), {"person": {"role": "assignee", "ids": ["bob"]}})
        assert policy.OPEN_LEFT_OUT.format(counts="1 in_progress, 1 not_started") in text.splitlines()

    @pytest.mark.parametrize("states", [
        ("not_started", "in_progress", "open"), ("in_progress",), ("not_started",), ("done", "cancelled"),
    ])
    async def test_a_question_that_means_what_it_names_reads_the_store_once_and_says_nothing(
        self, ask: Asker, states: tuple[str, ...],
    ) -> None:
        g = self.tracker(stored_open=5)
        _, text = await ask.once(g, where=[field("state_category", *states)])
        assert "Left out" not in text and g.calls.count("scan") == 1

    async def test_nothing_left_out_is_not_said(self, ask: Asker) -> None:
        g = Graph()
        g.add(Node("o", "open", state="open"))
        g.add(Node("hidden", "not for the asker", state="not_started"), readable=False)
        assert "Left out" not in await ask(g, field("state_category", "open"))

    async def test_a_later_page_does_not_count_again(self, ask: Asker) -> None:
        g = self.tracker(stored_open=5)
        _, first = await ask.once(g, where=[field("state_category", "open")], limit=2)
        cursor = first.split('cursor="')[1].split('"')[0]
        g.calls.clear()
        _, second = await ask.once(g, where=[field("state_category", "open")], limit=2, cursor=cursor)
        assert "Records 3-4 of 5" in second and "Left out" not in second and g.calls.count("scan") == 1

    async def test_a_count_that_fails_leaves_the_answer_as_it_is(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        g, scan, scans = self.tracker(stored_open=5), Graph.get_record_query_candidates, []

        async def second_fails(self: Graph, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
            scans.append(1)
            if len(scans) > 1:
                raise RuntimeError("graph down")
            return await scan(self, org_id, **kw)

        monkeypatch.setattr(Graph, "get_record_query_candidates", second_fails)
        ok, text = await ask.once(g, where=[field("state_category", "open")])
        assert ok and len(scans) == 2 and text.startswith("Total: 5 matching") and "Left out" not in text

    def test_the_tool_says_what_open_means_in_everyday_words(self) -> None:
        assert 'everyday "open" (not done) is not_started, in_progress, open together' in op.work_guide()
