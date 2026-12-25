"""The same plan asked of a Jira-shaped and a Linear-shaped world gives the same
records (``spec.py``): what lies within a container (a Jira epic, a Linear
project), the children of an item, sprint or cycle members, filtered and not,
for an asker who cannot open one item (which hides what lies below it in a walk,
but not an item whose own field names a sprint). Each world answers through its own
declared membership: PARENT_CHILD for the epic, a record link into the project,
a property for the sprint.
"""

from __future__ import annotations

from typing import Any

import pytest

from app import edition_config
from app.modules.retrieval.record_query import extensions, policy
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.modules.retrieval.record_query_conformance import spec
from tests.unit.modules.retrieval.record_query_conformance.graph import context

OPEN = {"field": "state_category", "in": ["open", "in_progress", "not_started"]}


@pytest.fixture(autouse=True)
def _inside_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("app.modules.retrieval.record_query.inside:INSIDE",))
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


async def ask(world: spec.World, where: list[dict[str, Any]], *, declared: bool = True) -> tuple[set[str], Any]:
    async def reader(ctx: Any, connector_ids: Any) -> dict[str, Any]:  # noqa: ANN401
        return {world.connector_id: world.declaration} if declared and world.connector_id in connector_ids else {}

    def name_to_id(cond: dict[str, Any]) -> dict[str, Any]:
        if "inside" in cond:
            return {"inside": {**cond["inside"], "id": world.ids[cond["inside"]["id"]]}}
        if cond.get("field") == "parent" and "in" in cond:
            return {**cond, "in": [world.ids[n] for n in cond["in"]]}
        return cond

    query = RecordQuery.model_validate({"where": [name_to_id(c) for c in where], "limit": 50})
    result = await run_record_query(world.graph, context(world.connector_id), query, declarations=reader)
    return world.names({r["record_id"] for r in result.rows}), result


QUESTIONS: dict[str, list[dict[str, Any]]] = {
    "direct items of a container": [{"inside": {"id": "Checkout", "depth": 1}}],
    "open direct items of a container": [{"inside": {"id": "Checkout", "depth": 1}}, OPEN],
    "everything within a container": [{"inside": {"id": "Checkout"}}],
    "open items two levels down": [{"inside": {"id": "Checkout", "depth": 2}}, OPEN],
    "items of a container joined by the older field": [{"inside": {"id": "Search", "depth": 1}}],
    "an empty container": [{"inside": {"id": "Empty"}}],
    "children of an item": [{"field": "parent", "in": ["cart"]}],
    "children of an item below an item": [{"inside": {"id": "cart", "depth": 2}}],
    "sprint members": [{"inside": {"id": "S9"}}],
    "open sprint members": [{"inside": {"id": "S10"}}, OPEN],
}


@pytest.mark.parametrize("question", QUESTIONS)
async def test_both_worlds_give_the_same_records_and_labels(question: str) -> None:
    where = QUESTIONS[question]
    (jira_names, jira), (linear_names, linear) = await ask(spec.jira(spec.PLAN), where), await ask(
        spec.linear(spec.PLAN), where)
    assert jira_names == linear_names, question
    assert (jira.total, jira.approximate, jira.not_exact) == (linear.total, linear.approximate, linear.not_exact)
    assert "hidden" not in jira_names


async def test_the_counts_are_the_ones_the_plan_says() -> None:
    world = spec.jira(spec.PLAN)
    names, _ = await ask(world, QUESTIONS["everything within a container"])
    # The hidden item and its sub-item are not counted; the epic-link item is.
    assert names == {"cart", "pay", "receipt", "legacy", "cart-ui", "cart-api", "cart-api-test"}
    names, _ = await ask(world, QUESTIONS["sprint members"])
    # Sprint membership is the item's own field, so an item below a hidden one is still a member.
    assert names == {"cart", "pay", "cart-ui", "hidden-sub"}


async def test_a_declared_empty_container_is_an_exact_zero_and_an_undeclared_one_is_labelled() -> None:
    _, declared = await ask(spec.jira(spec.PLAN), QUESTIONS["an empty container"])
    _, undeclared = await ask(spec.jira(spec.PLAN), QUESTIONS["an empty container"], declared=False)
    assert (declared.total, declared.not_exact) == (0, [])
    assert (undeclared.total, undeclared.not_exact) == (0, [policy.UNDECLARED_ZERO])


async def test_an_undeclared_jira_world_gives_the_same_epic_children_by_the_fallback() -> None:
    world = spec.jira(spec.PLAN)
    declared, _ = await ask(world, QUESTIONS["everything within a container"])
    fallback, result = await ask(world, QUESTIONS["everything within a container"], declared=False)
    assert fallback == declared and result.not_exact == []


@pytest.mark.parametrize("build", [spec.jira, spec.linear])
async def test_a_sprint_root_without_a_declaration_is_refused(build: Any) -> None:  # noqa: ANN401
    from app.modules.retrieval.record_query.engine import QueryNotRunnable

    with pytest.raises(QueryNotRunnable):
        await ask(build(spec.PLAN), QUESTIONS["sprint members"], declared=False)
