"""The walk a record query pushes down, as the Neo4j and ArangoDB providers hand it back: with several roots, the edges
to a root that lies below another root are kept, and a walk a bound cut says so. The statements themselves run against
real servers in ``tests/integration/graph_db/test_record_query_real_backends.py``."""
from __future__ import annotations

import logging
import random
import re
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_query.engine import prune_walk
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_query_rows import (
    WALK_EDGES_PER_NODE,
    WALK_PARENTS_PER_RECORD,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.unit.modules.retrieval.test_record_query_walk import World, alone, generated

# A epic > B story > C, D sub-tasks; the story lies below itself through C.
BELOW = {"A": ["B"], "B": ["C", "D"], "C": ["B"]}


def _pushed(*roots: str, **walk: Any) -> Pushdown:  # noqa: ANN401
    return Pushdown(walk={"ids": list(roots), "link_relations": [], "depth": 1, "record_types": ["TICKET"], **walk})


async def _neo4j(pushed: Pushdown, scan_cap: int = 100) -> Any:  # noqa: ANN401
    async def execute_query(query: str, parameters: dict[str, Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "frontier" not in parameters:
            return []
        rows = [{"parent": p, "id": c, "connectorId": "app"} for p in parameters["frontier"] for c in BELOW.get(p, [])]
        return rows[:parameters["limit"]]

    provider = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.client = MagicMock(execute_query=execute_query)
    return await provider.get_record_query_candidates("org", connector_ids=["app"], pushdown=pushed, scan_cap=scan_cap)


async def _arango(pushed: Pushdown, rows: list[dict[str, Any]], scan_cap: int = 100) -> Any:  # noqa: ANN401
    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.execute_query = AsyncMock(side_effect=[rows, [{"keys": [], "capped": False}]])
    found = await provider.get_record_query_candidates(
        "org", connector_ids=["app"], pushdown=pushed, scan_cap=scan_cap)
    return found, provider.execute_query.await_args_list[0].args[0]


def _row(record: str, *parents: str, cut: bool = False) -> dict[str, Any]:
    return {"id": record, "connectorId": "app", "parents": list(parents), "linkedFrom": [], "cut": cut}


def _edges(found: Any) -> set[tuple[str, str]]:  # noqa: ANN401
    return {(e.id, e.parent_id) for e in found.walk}


async def test_neo4j_keeps_the_edge_to_a_root_below_another_root() -> None:
    found = await _neo4j(_pushed("A", "B"))
    assert _edges(found) == {("B", "A"), ("C", "B"), ("D", "B"), ("B", "C")} and not found.walk_capped
    # Alone, a root has nothing above it to be reached from.
    assert _edges(await _neo4j(_pushed("B"))) == {("C", "B"), ("D", "B")}


async def test_arangodb_keeps_the_edge_to_a_root_below_another_root() -> None:
    rows = [_row("B", "A", "C"), _row("C", "B"), _row("D", "B")]
    found, _ = await _arango(_pushed("A", "B"), rows)
    assert _edges(found) == {("B", "A"), ("C", "B"), ("D", "B"), ("B", "C")} and not found.walk_capped


@pytest.mark.parametrize("cut", [True, False])
async def test_arangodb_says_a_walk_was_cut_when_repeats_filled_its_bound(cut: bool) -> None:
    """Two roots reach the same records, and each reach counts against the bound: the records read can be fewer than the
    cap though others were left unread."""
    found, query = await _arango(_pushed("A", "B"), [_row("B", "A", cut=cut), _row("C", "B", cut=cut)], scan_cap=3)
    assert found.walk_capped is cut
    assert "LET cut = LENGTH(walked) >= @visits OR LENGTH(linked) >= @visits" in query


@pytest.mark.parametrize(("others", "whole"), [(WALK_PARENTS_PER_RECORD - 1, True), (WALK_PARENTS_PER_RECORD, False)])
async def test_arangodb_says_a_walk_was_cut_when_a_record_has_more_parents_than_it_reads(others: int, *, whole: bool) -> None:
    """The parents of a record come in no fixed order. Here the only one in the walk, its root, comes last. Each is over
    both relations, and is one parent."""
    below: dict[str, list[str]] = {**{f"outside{i}": ["X"] for i in range(others)}, "A": ["X"], "X": []}
    both = {(p, c): ("PARENT_CHILD", "ATTACHMENT") for p in below for c in below[p]}
    walk = {"ids": ["A"], "link_relations": [], "depth": 1, "record_types": ["TICKET"], "root_children": True}
    found = await _found("arangodb", Held(below, dict.fromkeys(below, []), both), walk, 100, random.Random(0))
    assert (_edges(found), found.walk_capped) == ({("X", "A")} if whole else set(), not whole)


async def test_a_cut_walk_from_nested_roots_says_so_on_neo4j() -> None:
    assert (await _neo4j(_pushed("A", "B"), scan_cap=1)).walk_capped


class Held(NamedTuple):
    """What a stand-in store holds: ``below`` over containment, ``links`` over a record link. ``relations`` has the
    relations of each pair in ``below``: an edge each."""

    below: dict[str, list[str]]
    links: dict[str, list[str]]
    relations: dict[tuple[str, str], tuple[str, ...]]

    def contained(self, parent: str, params: dict[str, Any]) -> list[str]:
        """An entry for every edge out of ``parent`` the statement's parameter names, so a pair under both is two."""
        return [c for c in self.below[parent] for r in self.relations[parent, c] if r in params["containment"]]


def _held(below: dict[str, list[str]], links: dict[str, list[str]], seed: int) -> Held:
    """Each record a child, an attachment, or both, of each record above it."""
    rng = random.Random(seed + 77_000)
    return Held(below, links, {(p, c): rng.choice([("PARENT_CHILD",), ("ATTACHMENT",), ("PARENT_CHILD", "ATTACHMENT")])
                               for p in below for c in below[p]})


def _neo4j_rows(held: Held, walk: dict[str, Any], query: str, params: dict[str, Any], rng: random.Random) -> list[Any]:
    """One level of the walk, in no fixed order: the store promises none."""
    rows = []
    for parent in params.get("frontier", ()):
        first = "RECORD_LINK" in query
        step = [] if first and not walk["root_children"] else held.contained(parent, params)
        found = [*step, *(held.links[parent] if first else ())]
        rows += [{"parent": parent, "id": c, "connectorId": "app"}
                 for c in (dict.fromkeys(found) if "UNION" in query or "RETURN DISTINCT" in query else found)]
    rng.shuffle(rows)
    return rows[:params.get("limit")]


def _arango_rows(held: Held, query: str, params: dict[str, Any], rng: random.Random) -> list[Any]:
    """The traversal as its text reads: one search per start, each record once a start, one bound on the visits of all
    of them, then the sort by level and the bound on records, in the order the statement has them."""
    visits, starts = params["visits"], rng.sample(params["roots"], len(params["roots"]))
    linked = [(s, v) for s in starts for v in held.links[s]][:visits] if params["links"] else []
    begin = [(s, 0) for s in starts if params["root_children"]] + [(v, 1) for v in dict.fromkeys(v for _, v in linked)]
    walked: list[tuple[str, int]] = []
    for start, base in begin:
        seen, queue = {start}, [(start, base)]
        for at, level in queue:
            for child in held.contained(at, params) if level < params["levels"] else ():
                if child not in seen:
                    seen.add(child)
                    queue.append((child, level + 1))
                    walked.append((child, level + 1))
    cut = len(walked) >= visits or len(linked) >= visits
    depth: dict[str, int] = {}
    for record, level in walked[:visits] + [(v, 1) for _, v in linked]:
        depth[record] = min(level, depth.get(record, level))
    kept = sorted(depth)
    for step in re.findall(r"^ {12}(SORT depth, key|LIMIT @limit)$", query, re.MULTILINE):
        kept = kept[:params["limit"]] if step.startswith("LIMIT") else sorted(kept, key=lambda r: (depth[r], r))
    above = {r: [p for p in held.below for c in held.contained(p, params) if c == r] for r in kept}
    if "COLLECT parent = pv._key" in query:
        above = {r: list(dict.fromkeys(parents)) for r, parents in above.items()}
    return [{"id": r, "connectorId": "app", "cut": cut, "linkedFrom": [s for s, v in linked if v == r],
             "parents": above[r][:params["parents_read"]]} for r in kept]


async def _found(store: str, held: Held, walk: dict[str, Any], cap: int, rng: random.Random) -> Any:  # noqa: ANN401
    log = MagicMock(spec=logging.Logger)
    if store == "neo4j":
        async def execute_query(query: str, parameters: dict[str, Any], **_: Any) -> list[Any]:  # noqa: ANN401
            return _neo4j_rows(held, walk, query, parameters, rng)
        provider: Any = Neo4jProvider(logger=log, config_service=MagicMock())
        provider.client = MagicMock(execute_query=execute_query)
    else:
        async def execute_query(query: str, bind_vars: dict[str, Any], **_: Any) -> list[Any]:  # noqa: ANN401
            return _arango_rows(held, query, bind_vars, rng) if "roots" in bind_vars else [{"keys": [], "capped": False}]
        provider = ArangoHTTPProvider(logger=log, config_service=MagicMock())
        provider.execute_query = execute_query
    return await provider.get_record_query_candidates(
        "org", connector_ids=["app"], pushdown=Pushdown(walk=walk), scan_cap=cap)


def _tree(rng: random.Random) -> tuple[dict[str, list[str]], list[str]]:
    names = [f"r{i}" for i in range(rng.randint(2, 40))]
    below: dict[str, list[str]] = {n: [] for n in names}
    for i, name in enumerate(names[1:], start=1):
        below[names[rng.randrange(max(0, i - 6), i)]].append(name)
    return below, rng.sample(names, rng.randint(1, min(12, len(names))))


@pytest.mark.parametrize("store", ["neo4j", "arangodb"])
async def test_records_found_twice_do_not_make_a_whole_walk_of_a_tree_a_cut_one(store: str) -> None:
    """In a tree a walk of one level, read one past it, meets a record from at most two of its roots: its parent and
    the parent of that one. With a cap that just holds them, whoever may open them, nothing is missing."""
    for seed in range(150):
        rng = random.Random(seed)
        below, roots = _tree(rng)
        walk = {"ids": roots, "link_relations": [], "depth": 1, "record_types": ["TICKET"], "root_children": True}
        edges = {(c, r) for r in roots for c in below[r]} | {(d, c) for r in roots for c in below[r] for d in below[c]}
        for cap in {max(len(roots), len({c for c, _ in edges} - set(roots))), 100}:
            found = await _found(store, _held(below, dict.fromkeys(below, []), seed), walk, cap, rng)
            assert (_edges(found), found.walk_capped) == (edges, False), (f"seed {seed}", cap, roots, below)


@pytest.mark.parametrize("store", ["neo4j", "arangodb"])
async def test_a_walk_over_its_cap_keeps_the_records_nearest_to_its_roots(store: str) -> None:
    """Several roots, more records than the cap, and few enough visits that the cap is what cuts: no record left out
    lies nearer to a root than one that is kept."""
    mixed = 0
    for seed in range(300):
        rng = random.Random(seed)
        below, roots = _tree(rng)
        depth = rng.randint(1, 5)
        reach = [alone(World(below, frozenset(below), roots), root, depth + 1) for root in roots]
        level = {r: min(m[r] for m in reach if r in m) for m in reach for r in m}
        nearest = sorted(level[r] for r in level.keys() - set(roots))
        walk = {"ids": roots, "link_relations": [], "depth": depth, "record_types": ["TICKET"], "root_children": True}
        for cap in range(1, len(nearest)):
            if len(roots) == 1 or sum(map(len, reach)) > WALK_EDGES_PER_NODE * cap:
                continue
            found = await _found(store, _held(below, dict.fromkeys(below, []), seed), walk, cap, rng)
            kept, why = {e.id for e in found.walk} - set(roots), (f"seed {seed}", cap, walk, below)
            assert found.walk_capped and sorted(level[r] for r in kept) == nearest[:cap], why
            mixed += nearest[cap - 1] < nearest[-1]
    assert mixed > 50, mixed


@pytest.mark.parametrize("linked", [False, True], ids=["children", "links and children"])
@pytest.mark.parametrize("store", ["neo4j", "arangodb"])
async def test_a_walk_holds_what_each_root_holds_alone_or_says_it_was_cut(store: str, linked: bool) -> None:
    """The providers' own code over a stand-in that follows their statements, at every cap. It does not show that a
    statement parses."""
    whole = cut = 0
    for seed in range(150):
        rng = random.Random(seed)
        world = generated(rng)
        if not world.roots:
            continue
        links = {n: [m for m in world.below if linked and m != n and rng.random() < 0.15] for n in world.below}
        root_children = not linked or rng.random() < 0.5
        # Without the roots' own children the rule holds one level down only.
        depth = rng.randint(1, 5) if root_children else 1
        walk = {"ids": world.roots, "link_relations": ["L"] if linked else [], "depth": depth,
                "record_types": ["TICKET"], "root_children": root_children}
        want: dict[str, int] = {}
        for root in world.roots:
            first = [*links[root], *(world.below[root] if root_children else ())]
            for record, level in alone(world._replace(below={**world.below, root: first}), root, depth).items():
                want[record] = min(level, want.get(record, level))
        reached = {e.id for e in (await _found(store, _held(world.below, links, seed), walk, 1_000, rng)).walk} - set(world.roots)
        # The cap that just holds every record is the one repeats can fill unseen.
        for cap in (1, 2, 3, 5, 8, max(1, len(reached)), 1_000):
            found = await _found(store, _held(world.below, links, seed), walk, cap, rng)
            got, why = prune_walk(world.roots, found.walk, world.readable, depth), (f"seed {seed}", cap, walk, world, links)
            assert got.members <= want.keys(), why
            assert found.walk_capped or got.levels == want, why
            assert len({e.id for e in found.walk} - set(world.roots)) <= cap, why
            assert cap < 1_000 or not found.walk_capped, why
            whole += not found.walk_capped
            cut += found.walk_capped
    assert min(whole, cut) > 100, (whole, cut)


async def _bound_containment(store: str, pushed: Pushdown) -> list[list[str]]:
    seen: list[list[str]] = []
    if store == "neo4j":
        async def execute_query(query: str, parameters: dict[str, Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            if "frontier" in parameters:
                seen.append(parameters["containment"])
            return []
        provider = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
        provider.client = MagicMock(execute_query=execute_query)
        await provider.get_record_query_candidates("org", connector_ids=["app"], pushdown=pushed, scan_cap=100)
        return seen
    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.execute_query = AsyncMock(side_effect=[[], [{"keys": [], "capped": False}]])
    await provider.get_record_query_candidates("org", connector_ids=["app"], pushdown=pushed, scan_cap=100)
    return [provider.execute_query.await_args_list[0].kwargs["bind_vars"]["containment"]]


@pytest.mark.parametrize("store", ["neo4j", "arangodb"])
async def test_a_walk_follows_the_containment_relations_it_pushes(store: str) -> None:
    # An attachments walk must not reach a folder joined to the page as its child.
    assert await _bound_containment(store, _pushed("A", containment=["ATTACHMENT"])) == [["ATTACHMENT"]]
    assert await _bound_containment(store, _pushed("A")) == [["PARENT_CHILD", "ATTACHMENT"]]
    with pytest.raises(ValueError, match="not a containment relation"):
        await _bound_containment(store, _pushed("A", containment=["LINKED_TO"]))
