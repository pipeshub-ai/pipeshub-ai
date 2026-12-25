"""Properties over random work worlds (``graph.WorkGraph``), seeded:

- A breakdown by parent adds up: the groups shown, the "no parent you can
  open" bucket and the other group sum to the total, whatever the number of
  groups shown and the cap on distinct keys; and no group is a parent the
  asker cannot open.
- A relation the source may store another way is never an exact zero: inside
  a readable work root of an undeclared source that reaches nothing is
  labelled; inside an iteration, release or project root with no declaration
  is refused, even when PARENT_CHILD edges hang below it; linked_to a record
  with sub-items but no links points to inside.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from app import edition_config
from app.modules.retrieval.record_query import extensions, policy
from app.modules.retrieval.record_query.engine import QueryNotRunnable, run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

CASES = 200
STATES = ("open", "in_progress", "done")


@pytest.fixture(autouse=True)
def _inside_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("app.modules.retrieval.record_query.inside:INSIDE",))
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


def world(seed: int, size: int = 30) -> WorkGraph:
    rng = random.Random(seed)
    g = WorkGraph()
    for i in range(size):
        parent = f"n{rng.randrange(i)}" if i and rng.random() < 0.7 else None
        g.add(Node(f"n{i}", f"Item {i}", state=rng.choice(STATES)), parent, readable=rng.random() >= 0.2)
    return g


def _parts(result: Any) -> int:  # noqa: ANN401
    return sum(g.count for g in [*result.groups, *result.unassigned, *([result.other] if result.other else [])])


@pytest.mark.parametrize("seed", range(CASES))
async def test_a_breakdown_by_parent_adds_up_to_the_total(seed: int) -> None:
    rng = random.Random(seed * 31 + 7)
    g = world(seed)
    where = [{"field": "state_category", "in": rng.sample(STATES, rng.randint(1, 3))}]
    query = RecordQuery.model_validate({"where": where, "group_by": {"field": "parent"}, "top": rng.randint(1, 4),
                                        "limit": 1})
    result = await run_record_query(g, context("tracker"), query, group_key_cap=rng.randint(1, 6))
    assert _parts(result) == result.total, seed
    assert {grp.key for grp in result.groups} <= g.readable, seed


@pytest.mark.parametrize("seed", range(CASES))
async def test_an_undeclared_work_root_that_reaches_nothing_is_never_an_exact_zero(seed: int) -> None:
    rng = random.Random(seed * 17 + 1)
    g = world(seed)
    root = rng.choice(sorted(g.readable))
    query = RecordQuery.model_validate({"where": [{"inside": {"id": root, "depth": rng.choice((1, 2, 8))}}]})
    result = await run_record_query(g, context("tracker"), query)
    if result.total == 0:
        assert result.not_exact == [policy.UNDECLARED_ZERO], (seed, root)
    else:
        assert result.not_exact == [], (seed, root)


@pytest.mark.parametrize("root_type", ["ITERATION", "RELEASE", "PROJECT"])
@pytest.mark.parametrize("seed", range(0, CASES, 20))
async def test_a_root_held_another_way_is_refused_not_walked(seed: int, root_type: str) -> None:
    g = world(seed)
    g.add(Node("root", "Planned work", record_type=root_type))
    # Edges below it would answer a number by walking them, a wrong one for a source that holds members elsewhere.
    for child in sorted(g.readable)[:3]:
        g.children.append(("root", child))
    with pytest.raises(QueryNotRunnable):
        await run_record_query(g, context("tracker"), RecordQuery.model_validate({"where": [{"inside": {"id": "root"}}]}))


@pytest.mark.parametrize("seed", range(0, CASES, 10))
async def test_linked_to_a_record_with_sub_items_and_no_links_points_to_inside(seed: int) -> None:
    g = world(seed)
    parents = sorted({p for p, c in g.children if p in g.readable and c in g.readable})
    if not parents:
        pytest.skip("no readable parent with a readable child in this world")
    root = parents[0]
    result = await run_record_query(g, context("tracker"), RecordQuery.model_validate(
        {"where": [{"linked_to": {"ids": [root]}}]}))
    readable_children = sum(1 for p, c in g.children if p == root and c in g.readable)
    assert result.total == 0
    assert policy.LINKED_ZERO_GUARD.format(record_id=root, n=str(readable_children)) in result.notes
