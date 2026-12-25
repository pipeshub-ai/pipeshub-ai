"""``linked_to`` with a ``relation`` matches the link in either direction (the
row read and the scan drop it), so "BLOCKS on X" counts what blocks X and what X
blocks. Until direction is read, the answer says so in one fixed line, so the
number is true of what the line names."""

from __future__ import annotations

from app.agents.actions.knowledge_graph.ops.record_query import render
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

LINE = policy.EITHER_DIRECTION.format(relation="BLOCKS")


def blocking() -> WorkGraph:
    g = WorkGraph()
    for key in ("A", "X", "B", "C"):
        g.add(Node(key, f"{key} title"))
    g.links += [("A", "X", "BLOCKS"), ("X", "B", "BLOCKS"), ("C", "X", "RELATES")]
    return g


async def answer(linked_to: dict) -> tuple[set[str], str]:
    q = RecordQuery.model_validate({"where": [{"linked_to": linked_to}], "limit": 50})
    result = await run_record_query(blocking(), context("tracker"), q)
    return {r["record_id"] for r in result.rows}, render(q, result)


async def test_a_relation_counts_both_directions_and_the_answer_says_so() -> None:
    ids, text = await answer({"ids": ["X"], "relation": "BLOCKS"})
    assert ids == {"A", "B"}
    assert LINE in text


async def test_the_line_is_said_once_even_when_two_conditions_name_the_relation() -> None:
    q = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["X"], "relation": "BLOCKS"}},
                                              {"not": {"linked_to": {"ids": ["C"], "relation": "BLOCKS"}}}]})
    text = render(q, await run_record_query(blocking(), context("tracker"), q))
    assert text.count(LINE) == 1


async def test_no_relation_says_nothing_about_direction() -> None:
    ids, text = await answer({"ids": ["X"]})
    assert ids == {"A", "B", "C"}
    assert "either direction" not in text
