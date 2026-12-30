"""Which nodes the walk from the App reaches (`Neo4jProvider._kh_v3_reaching_app`): the decision made in Python over the steps the store returns, one statement a level.

The store is a stub that answers a frontier with the allowed steps of an in-memory hierarchy, one row a parent as the statement does.
"""
from __future__ import annotations

import random
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

APP = "app"


class Store:
    """``steps[child]`` is the list of parents the hop allows a step to; a parent equal to APP is the App."""

    def __init__(self, steps: dict[str, list[str]]) -> None:
        self.steps, self.statements = steps, []

    async def query(self, query: str, parameters: dict, txn_id: str | None = None, **_: object) -> list[dict]:
        frontier = parameters["frontier"]
        self.statements.append(list(frontier))
        by_parent: dict[str, list[str]] = {}
        for child in frontier:
            for parent in self.steps.get(child, []):
                by_parent.setdefault(parent, []).append(child)
        return [{"parent": parent, "top": parent == APP, "children": children} for parent, children in by_parent.items()]


def _provider(store: Store, chunk: int | None = None) -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider._kh_query = store.query
    if chunk:
        provider._KH_REACH_CHUNK = chunk
    return provider


async def _reached(steps: dict[str, list[str]], starts: list[str], chunk: int | None = None) -> tuple[set[str], Store]:
    store = Store(steps)
    got = await _provider(store, chunk)._kh_v3_reaching_app("a1", starts, state=False, transaction=None, cross=None, granted_ids=[])
    return got & set(starts), store      # the set holds the ancestors that reach the App too; what is asked of it is which of the starts do


@pytest.mark.asyncio
async def test_a_chain_to_the_app_is_reached_and_one_that_stops_short_is_not() -> None:
    got, _ = await _reached({"c": ["b"], "b": ["a"], "a": [APP], "x": ["y"], "y": []}, ["c", "x"])
    assert got == {"c"}


@pytest.mark.asyncio
async def test_a_node_with_one_reaching_parent_among_others_is_reached() -> None:
    got, _ = await _reached({"n": ["dead", "p"], "dead": [], "p": [APP]}, ["n"])
    assert got == {"n"}


@pytest.mark.asyncio
async def test_a_shared_ancestor_is_read_once_for_every_node_below_it() -> None:
    steps = {f"n{i}": ["mid"] for i in range(50)} | {"mid": ["top"], "top": [APP]}
    got, store = await _reached(steps, [f"n{i}" for i in range(50)])
    assert got == {f"n{i}" for i in range(50)}
    assert store.statements == [[f"n{i}" for i in range(50)], ["mid"], ["top"]]      # a level a statement, each ancestor once


@pytest.mark.asyncio
async def test_a_cycle_ends_the_walk_and_reaches_nothing() -> None:
    got, store = await _reached({"a": ["b"], "b": ["a"]}, ["a"])
    assert got == set()
    assert len(store.statements) <= 3


@pytest.mark.asyncio
async def test_a_cycle_with_a_way_out_still_reaches_the_app() -> None:
    got, _ = await _reached({"a": ["b"], "b": ["a", APP]}, ["a"])
    assert got == {"a"}


@pytest.mark.asyncio
async def test_a_node_the_app_holds_directly_is_reached_in_one_statement() -> None:
    got, store = await _reached({"t": [APP]}, ["t"])
    assert got == {"t"} and len(store.statements) == 1


@pytest.mark.asyncio
async def test_a_frontier_wider_than_a_statement_takes_several_and_gives_the_same_answer() -> None:
    steps = {f"n{i}": [f"p{i % 3}"] for i in range(7)} | {"p0": [APP], "p1": ["p0"], "p2": []}
    whole, _ = await _reached(steps, [f"n{i}" for i in range(7)])
    parts, store = await _reached(steps, [f"n{i}" for i in range(7)], chunk=2)
    assert parts == whole == {"n0", "n1", "n3", "n4", "n6"}
    assert max(len(f) for f in store.statements) <= 2


@pytest.mark.asyncio
async def test_a_hierarchy_deeper_than_the_bound_is_cut() -> None:
    steps = {f"n{i}": [f"n{i + 1}"] for i in range(60)} | {"n60": [APP]}
    got, store = await _reached(steps, ["n0", "n55"])
    assert got == {"n55"} and len(store.statements) == 50      # n0 would need 61 steps; 50 are read


def _chain(length: int) -> dict[str, list[str]]:
    """n0 is ``length`` steps below the App: n0 -> n1 -> ... -> n(length-1) -> App."""
    return {f"n{i}": [f"n{i + 1}"] for i in range(length - 1)} | {f"n{length - 1}": [APP]}


@pytest.mark.asyncio
@pytest.mark.parametrize(("starts", "reached"), [
    (["n0"], []),                       # 61 steps
    (["n0", "n15"], ["n15"]),           # n15 is 46 steps below: its own route is short enough, n0's through it is 61
    (["n0", "n11"], ["n11"]),
    (["n0", "n10"], []),                # n10 is 51 steps below
    (["n10", "n11"], ["n11"]),
    (["n60", "n59", "n11"], ["n60", "n59", "n11"]),
])
async def test_the_bound_is_each_nodes_own_route_not_the_routes_through_other_starts(starts: list[str], reached: list[str]) -> None:
    got, _ = await _reached(_chain(61), starts)
    assert got == set(reached)


@pytest.mark.asyncio
async def test_a_deep_chain_with_two_granted_nodes_keeps_the_deeper_one_a_seed() -> None:
    """g1 .. g61 under the App, granted {g20, g61}: g61 is 61 steps down, so it is no more reached for g20 being granted."""
    steps = {f"g{i}": [f"g{i - 1}"] for i in range(2, 62)} | {"g1": [APP]}
    got, _ = await _reached(steps, ["g20", "g61"])
    assert got == {"g20"}


def _reference(steps: dict[str, list[str]], start: str) -> bool:
    """The per-node walk: a route of 1 to 50 steps from ``start`` to the App, found by a breadth-first search of that start alone."""
    level, seen = [start], {start}
    for _ in range(50):
        nxt = []
        for node in level:
            for parent in steps.get(node, []):
                if parent == APP:
                    return True
                if parent not in seen:
                    seen.add(parent)
                    nxt.append(parent)
        level = nxt
    return False


def _world(seed: int) -> tuple[dict[str, list[str]], list[str]]:
    """A hierarchy of 5 to 120 nodes: chains of up to 70 levels, several parents, cycles, dead ends; some nodes held by the App."""
    rng = random.Random(seed)
    names = [f"x{i}" for i in range(rng.randint(5, 120))]
    steps: dict[str, list[str]] = {n: [] for n in names}
    for i, name in enumerate(names):
        for _ in range(rng.choice([0, 1, 1, 1, 2, 3])):
            kind = rng.random()
            if kind < 0.08:
                steps[name].append(APP)
            elif kind < 0.75 and i:
                steps[name].append(names[max(0, i - rng.randint(1, 3))])      # a long chain
            else:
                steps[name].append(rng.choice(names))                         # any node: shares ancestors, closes cycles
    return steps, rng.sample(names, rng.randint(1, min(len(names), 12)))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(86_000, 86_400))
async def test_the_answer_is_the_per_node_walks_in_generated_hierarchies(seed: int) -> None:
    steps, starts = _world(seed)
    got, _ = await _reached(steps, starts)
    assert got == {s for s in starts if _reference(steps, s)}, (seed, starts)


@pytest.mark.asyncio
async def test_a_node_with_a_long_route_and_a_short_one_keeps_the_short_one() -> None:
    """The App holds a and b. x1 is 50 steps down by a long route from a (a -> c2 .. c49 -> x1) and 2 steps by b -> x1; x2 is the same with a and b swapped. y1 and y2 are
    one step below them: 3 steps by the short route, 51 by the long one. Both are reached, so a closure that kept the first depth it found (a depth-first search) fails whichever
    of a and b it takes first: the one it takes first gives its long route to one of x1, x2."""
    steps = {"a": [APP], "b": [APP]}
    for x, long_from, short_from in (("x1", "a", "b"), ("x2", "b", "a")):
        for i in range(2, 50):
            steps[f"{x}c{i}"] = [long_from if i == 2 else f"{x}c{i - 1}"]
        steps[x] = [f"{x}c49", short_from]
        steps["y" + x[1:]] = [x]
    got, _ = await _reached(steps, ["y1", "y2", "a", "b"])
    assert got == {"y1", "y2", "a", "b"}


@pytest.mark.asyncio
async def test_no_starts_ask_nothing() -> None:
    got, store = await _reached({}, [])
    assert got == set() and store.statements == []
