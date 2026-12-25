"""The walk a record query pushes down, as the Neo4j and ArangoDB providers hand it back: with several roots, the edges
to a root that lies below another root are kept, and a walk a bound cut says so. The statements themselves run against
real servers in ``tests/integration/graph_db/test_record_query_real_backends.py``."""
from __future__ import annotations

import logging
import random
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_query.engine import prune_walk
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.unit.modules.retrieval.test_record_query_walk import alone, generated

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
    assert "LET cut = LENGTH(walked) >= @limit OR LENGTH(linked) >= @limit" in query


async def test_a_cut_walk_from_nested_roots_says_so_on_neo4j() -> None:
    assert (await _neo4j(_pushed("A", "B"), scan_cap=1)).walk_capped


class Held(NamedTuple):
    """What a stand-in store holds: ``below`` over PARENT_CHILD, ``links`` over a record link."""

    below: dict[str, list[str]]
    links: dict[str, list[str]]


def _neo4j_rows(held: Held, walk: dict[str, Any], query: str, params: dict[str, Any], rng: random.Random) -> list[Any]:
    """One level of the walk, in no fixed order: the store promises none."""
    rows = []
    for parent in params.get("frontier", ()):
        first = "RECORD_LINK" in query
        step = [] if first and not walk["root_children"] else held.below[parent]
        rows += [{"parent": parent, "id": c, "connectorId": "app"}
                 for c in dict.fromkeys([*step, *(held.links[parent] if first else ())])]
    rng.shuffle(rows)
    return rows[:params.get("limit")]


def _arango_rows(held: Held, params: dict[str, Any], rng: random.Random) -> list[Any]:
    """The traversal as its text reads: one search per start, each record once a start, one limit over all of them."""
    limit, starts = params["limit"], rng.sample(params["roots"], len(params["roots"]))
    linked = [(s, v) for s in starts for v in held.links[s]][:limit] if params["links"] else []
    begin = [(s, 0) for s in starts if params["root_children"]] + [(v, 1) for v in dict.fromkeys(v for _, v in linked)]
    walked: list[tuple[str, int]] = []
    for start, base in begin:
        seen, queue = {start}, [(start, base)]
        for at, level in queue:
            for child in held.below[at] if level < params["levels"] else ():
                if child not in seen:
                    seen.add(child)
                    queue.append((child, level + 1))
                    walked.append((child, level + 1))
    cut = len(walked) >= limit or len(linked) >= limit
    depth: dict[str, int] = {}
    for record, level in walked[:limit] + [(v, 1) for _, v in linked]:
        depth[record] = min(level, depth.get(record, level))
    return [{"id": r, "connectorId": "app", "cut": cut, "linkedFrom": [s for s, v in linked if v == r],
             "parents": [p for p in held.below if r in held.below[p]][:params["parents_per_node"]]}
            for r in sorted(depth, key=lambda r: (depth[r], r))]


async def _found(store: str, held: Held, walk: dict[str, Any], cap: int, rng: random.Random) -> Any:  # noqa: ANN401
    log = MagicMock(spec=logging.Logger)
    if store == "neo4j":
        async def execute_query(query: str, parameters: dict[str, Any], **_: Any) -> list[Any]:  # noqa: ANN401
            return _neo4j_rows(held, walk, query, parameters, rng)
        provider: Any = Neo4jProvider(logger=log, config_service=MagicMock())
        provider.client = MagicMock(execute_query=execute_query)
    else:
        async def execute_query(query: str, bind_vars: dict[str, Any], **_: Any) -> list[Any]:  # noqa: ANN401
            return _arango_rows(held, bind_vars, rng) if "roots" in bind_vars else [{"keys": [], "capped": False}]
        provider = ArangoHTTPProvider(logger=log, config_service=MagicMock())
        provider.execute_query = execute_query
    return await provider.get_record_query_candidates(
        "org", connector_ids=["app"], pushdown=Pushdown(walk=walk), scan_cap=cap)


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
        for cap in (1, 2, 3, 5, 8, 1_000):
            found = await _found(store, Held(world.below, links), walk, cap, rng)
            got, why = prune_walk(world.roots, found.walk, world.readable, depth), (f"seed {seed}", cap, walk, world, links)
            assert got.members <= want.keys(), why
            assert found.walk_capped or got.levels == want, why
            assert len({e.id for e in found.walk} - set(world.roots)) <= cap, why
            assert cap < 1_000 or not found.walk_capped, why
            whole += not found.walk_capped
            cut += found.walk_capped
    assert min(whole, cut) > 100, (whole, cut)
