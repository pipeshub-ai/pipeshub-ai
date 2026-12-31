"""When ``find_records`` offers the answer a list of all its matches (``agent_loop/server_lists.py``), and which rows it
keeps for it: over the in-memory graph, with the real engine and access check."""

# ruff: noqa: ANN401 - stand-ins for the product's own signatures

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.agents.agent_loop.server_lists import SERVER_LISTS_KEY, ServerLists
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

TICKETS = {"field": "record_type", "in": ["TICKET"]}


class _Tool:
    """The tool as one run asks it; ``state`` is the run's."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, graph: WorkGraph, *, lists: bool = True) -> None:
        self.cited: list[list[str]] = []

        async def cite(_state: Any, _graph: Any, _org: str, facts: Mapping[str, str]) -> dict[str, str]:
            self.cited.append(list(facts))
            return {rid: f"ref{i}" for i, rid in enumerate(facts, 1)}

        monkeypatch.setattr(op, "cite_listed_records", cite)
        monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=context("tracker")))
        self.state: dict[str, Any] = {
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True),
            "graph_provider": graph,
        }
        if lists:
            self.state[SERVER_LISTS_KEY] = ServerLists()

    @property
    def lists(self) -> ServerLists:
        return self.state[SERVER_LISTS_KEY]

    async def __call__(self, **args: Any) -> str:
        ok, text = await op.execute_find_records(self.state, **{"where": [TICKETS], "limit": 50, **args})
        assert ok, text
        return text


def _graph(count: int, *, hidden: int = 7) -> WorkGraph:
    g = WorkGraph()
    for i in range(count):
        g.add(Node(f"t{i:04d}", f"[ENG-{i}] part {i}", state="open", updated=10_000 + i))
    for i in range(hidden):
        g.add(Node(f"hidden-{i}", "Not for the asker", state="open", updated=90_000 + i), readable=False)
    return g


@pytest.mark.parametrize("count", [0, 1, 10])
async def test_a_short_answer_is_the_same_to_the_letter(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    with_lists, without = _Tool(monkeypatch, _graph(count)), _Tool(monkeypatch, _graph(count), lists=False)
    assert await with_lists() == await without()
    assert not with_lists.lists.kept


@pytest.mark.parametrize("count", [11, 50, 51, 175, 2600])
async def test_the_rows_kept_are_all_the_asker_may_open_in_the_order_of_the_pages(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    tool = _Tool(monkeypatch, _graph(count))
    text = await tool(sort="oldest")
    [kept] = tool.lists.kept.values()
    assert kept.record_ids == [f"t{i:04d}" for i in range(min(count, 2000))]
    assert kept.total == count
    assert f"[[list {kept.handle} | title=Title]]" in text
    assert text.endswith("a grouping.") or count > 500
    assert "Not for the asker" not in text


async def test_what_the_asker_cannot_open_changes_no_letter(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, alone = _Tool(monkeypatch, _graph(60)), _Tool(monkeypatch, _graph(60, hidden=0))
    seen.lists.token = alone.lists.token = "7f3a"
    assert await seen() == await alone()


async def test_the_pages_in_turn_show_the_rows_of_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _Tool(monkeypatch, _graph(120))
    text, ids = await tool(sort="created desc"), []
    while True:
        ids += re.findall(r'"record_id":"(t\d+)"', text)
        more = re.search(r'cursor="([^"]+)"', text)
        if not more:
            break
        text = await tool(sort="created desc", cursor=more[1])
        assert "[[list" not in text  # the first page offered the whole list
    [kept] = tool.lists.kept.values()
    assert ids == kept.record_ids


@pytest.mark.parametrize("args", [{"limit": 0}, {"limit": 0, "group_by": {"field": "state_category"}}, {"limit": 0, "describe": ["state_category"]}])
async def test_a_count_offers_no_list_and_keeps_no_row(monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]) -> None:
    tool = _Tool(monkeypatch, _graph(60))
    text = await tool(**args)
    assert "[[list" not in text
    assert not tool.lists.kept


async def test_a_count_that_stopped_early_offers_no_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its rows are a part of the matches, in no order that can be told."""
    from app.modules.retrieval.record_query import engine

    own = engine.run_record_query

    async def stops(*args: Any, **kwargs: Any) -> Any:
        return await own(*args, **kwargs, scan_cap=30)

    monkeypatch.setattr(op, "run_record_query", stops)
    tool = _Tool(monkeypatch, _graph(60))
    text = await tool()
    assert "Total: at least 30" in text
    assert "[[list" not in text


async def test_a_row_is_cited_and_noted_as_read_only_when_it_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _Tool(monkeypatch, _graph(120))
    await tool(sort="oldest")
    [kept] = tool.lists.kept.values()
    assert "t0099" not in tool.state["known_record_ids"]
    rows = [kept.view(row) for row in kept.rows[90:100]]
    refs = await kept.cite(rows)
    assert list(refs) == [f"t{i:04d}" for i in range(90, 100)] == tool.cited[-1]
    assert "t0099" in tool.state["known_record_ids"]
    assert "t0110" not in tool.state["known_record_ids"]


async def test_a_run_keeps_only_so_many_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _Tool(monkeypatch, _graph(2000))
    offered = ["[[list" in await tool() for _ in range(5)]
    assert offered == [True, True, True, False, False]


async def test_an_engine_caller_that_asks_for_no_rows_gets_none() -> None:
    from app.modules.retrieval.record_query.engine import run_record_query
    from app.modules.retrieval.record_query.model import RecordQuery

    query = RecordQuery.model_validate({"where": [TICKETS], "limit": 5})
    assert (await run_record_query(_graph(20), context("tracker"), query)).in_order == []
