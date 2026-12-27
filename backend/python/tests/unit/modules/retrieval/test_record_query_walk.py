"""A walk from several roots is the union of the walks from each root alone.

Over generated graphs (cycles, records with several parents, records the asker
cannot open, roots below other roots), ``prune_walk`` over the edges
``bounded_walk`` keeps is compared with a reference that walks from one root
at a time and never looks at the code under test. A root reached only from
itself is not in its own answer, and a walk its cap cut is never called whole.
The same rule is then read off whole queries, and off every small graph.
"""

from __future__ import annotations

import itertools
import random
import re
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from app import edition_config
from app.modules.retrieval.record_query import extensions
from app.modules.retrieval.record_query.engine import prune_walk, run_record_query
from app.modules.retrieval.record_query.extensions import MAX_WALK_DEPTH
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.services.graph_db.common.record_query_rows import WalkEdge, bounded_walk
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

GRAPHS = 250


class World(NamedTuple):
    """``below`` holds each record's children; ``readable`` the records the asker can open."""

    below: dict[str, list[str]]
    readable: frozenset[str]
    roots: list[str]


def generated(rng: random.Random) -> World:
    names = [f"r{i}" for i in range(rng.randint(2, 12))]
    pairs = {(a, b) for a in names for b in names if rng.random() < rng.choice((0.08, 0.2))}
    below = {name: sorted(b for a, b in pairs if a == name) for name in names}
    readable = frozenset(name for name in names if rng.random() < 0.8)
    # The engine drops a root the asker cannot open before a walk starts.
    roots = rng.sample(sorted(readable), rng.randint(1, min(4, len(readable)))) if readable else []
    return World(below, readable, roots)


def alone(world: World, root: str, depth: int) -> dict[str, int]:
    """The reference: each record within ``root`` and its level, reached through records the asker can open."""
    levels: dict[str, int] = {}
    frontier = {root}
    for level in range(1, depth + 1):
        frontier = {c for p in frontier for c in world.below[p] if c in world.readable and c != root and c not in levels}
        levels |= dict.fromkeys(frontier, level)
    return levels


def together(world: World, depth: int) -> dict[str, int]:
    levels: dict[str, int] = {}
    for root in world.roots:
        for record, level in alone(world, root, depth).items():
            levels[record] = min(level, levels.get(record, level))
    return levels


def scanned(world: World, depth: int) -> list[WalkEdge]:
    """Every edge a store reads for a walk: level by level from all roots at once, access aside, one level past the depth."""
    edges, seen, frontier = [], set(world.roots), list(world.roots)
    for _ in range(depth + 1):
        step = [WalkEdge(child, parent, "app") for parent in frontier for child in world.below[parent]]
        edges += step
        frontier = [r for r in dict.fromkeys(e.id for e in step) if r not in seen]
        seen.update(frontier)
    return edges


@pytest.mark.parametrize("depth", range(1, MAX_WALK_DEPTH + 1))
def test_several_roots_reach_what_each_reaches_alone(depth: int) -> None:
    nested = 0
    for seed in range(GRAPHS):
        world = generated(random.Random(seed * 100 + depth))
        want = together(world, depth)
        walk, capped = bounded_walk(world.roots, scanned(world, depth), cap=1_000)
        got = prune_walk(world.roots, walk, world.readable, depth)
        assert (got.levels, got.members, capped) == (want, frozenset(want), False), (seed, world)
        # Something readable lies below the depth only when no root counts it.
        assert got.deeper is bool(together(world, depth + 1).keys() - want.keys()), (seed, world)
        nested += bool(want.keys() & set(world.roots))
    assert nested > GRAPHS // 10, "too few graphs have a root below another root"


@pytest.mark.parametrize("depth", range(1, MAX_WALK_DEPTH + 1))
def test_a_cut_walk_adds_nothing_and_says_it_was_cut(depth: int) -> None:
    cut = 0
    for seed in range(GRAPHS):
        rng = random.Random(seed * 100 + depth + 50)
        world, cap = generated(rng), rng.randint(1, 5)
        want = together(world, depth)
        walk, capped = bounded_walk(world.roots, scanned(world, depth), cap=cap)
        got = prune_walk(world.roots, walk, world.readable, depth)
        assert got.members <= want.keys(), (seed, cap, world)
        assert capped or got.members == want.keys(), (seed, cap, world)
        assert len({e.id for e in walk} - set(world.roots)) <= cap, (seed, cap, world)
        cut += capped
    assert cut > GRAPHS // 10, "too few walks were cut"


def _walk(below: dict[str, list[str]], roots: list[str], readable: str, depth: int) -> set[str]:
    world = World({name: below.get(name, []) for name in "ABCDE"}, frozenset(readable), roots)
    walk, _ = bounded_walk(roots, scanned(world, depth), cap=100)
    return set(prune_walk(roots, walk, world.readable, depth).members)


@pytest.mark.parametrize(("below", "roots", "readable", "depth", "want"), [
    pytest.param({"A": ["B"], "B": ["C"]}, ["A", "B"], "ABC", 1, "BC", id="a child named beside its parent"),
    pytest.param({"A": ["B"], "B": ["A"]}, ["A"], "AB", 8, "B", id="a root reached only from itself"),
    pytest.param({"A": ["A", "B"]}, ["A", "C"], "ABC", 8, "B", id="a root that is its own child"),
    pytest.param({"A": ["B"], "B": ["A"]}, ["A", "B"], "AB", 1, "AB", id="two roots below each other"),
    pytest.param({"A": ["B"], "B": ["C"], "C": ["A"]}, ["A", "C"], "ABC", 2, "ABC", id="a longer way round a cycle"),
    pytest.param({"A": ["B"], "B": ["C"]}, ["A", "C"], "AC", 8, "", id="a closed record between two roots"),
    pytest.param({"A": ["B"], "B": ["C"]}, ["A", "C"], "ABC", 1, "B", id="a root deeper than the depth"),
    pytest.param({"A": ["B", "C"]}, ["A", "B"], "AC", 1, "C", id="a named root the asker cannot open"),
])
def test_roots_below_other_roots(
    below: dict[str, list[str]], roots: list[str], readable: str, depth: int, want: str,
) -> None:
    assert _walk(below, roots, readable, depth) == set(want)


def test_every_small_graph_holds_what_each_root_holds_alone() -> None:
    """Every graph of 3 or 4 records with 1 to 4 edges between different records, from one, two and three roots, one
    and two levels down: no seed decides."""
    walks = 0
    for names in ("ABC", "ABCD"):
        pairs = list(itertools.permutations(names, 2))
        for graph in (g for size in range(1, 5) for g in itertools.combinations(pairs, size)):
            below = {name: [b for a, b in graph if a == name] for name in names}
            edges = [WalkEdge(b, a, "app") for a, b in graph]
            for roots, depth in itertools.product(("A", "AB", "ABC"), (1, 2)):
                world = World(below, frozenset(names), list(roots))
                want, got = together(world, depth), prune_walk(roots, edges, world.readable, depth)
                assert got.levels == want, (graph, roots, depth)
                assert got.deeper is bool(together(world, depth + 1).keys() - want.keys()), (graph, roots, depth)
                walks += 1
    assert walks > 5_000


@pytest.fixture
def _inside_registered(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("app.modules.retrieval.record_query.inside:INSIDE",))
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


class Asked(NamedTuple):
    graph: WorkGraph
    where: dict[str, Any]
    reach: list[str]  # the apps the asker reaches
    apps: list[str] | None  # the filter
    cap: int
    describe: list[str]  # naming content_state counts archived records too
    want: set[str]
    archived: set[str]  # held as well, and left out
    dropped: set[str]  # named, and closed, of an app that is not read, or no record at all


def asked(rng: random.Random) -> Asked:
    """A question over records of two apps, some closed, some of a type the walk does not enter, and its answer from the
    rule alone. Work items, or pages and files: a child, an attachment or both, some of them archived."""
    world, graph, app = generated(rng), WorkGraph(), {}
    content = rng.random() < 0.5
    held_type, other_type = ("CONFLUENCE_PAGE", "COMMENT") if content else ("TICKET", "FILE")
    for name, below in world.below.items():
        app[name] = "tracker" if rng.random() < 0.75 else "other"
        graph.add(Node(name, name, record_type=held_type if name in world.roots or rng.random() < 0.9 else other_type,
                       connector_id=app[name], content_state="archived" if content and rng.random() < 0.2 else None),
                  readable=name in world.readable)
        for child in below:
            relations = rng.choice([(graph.children,), (graph.attachments,), (graph.children, graph.attachments)])
            for relation in relations:
                relation.append((name, child))
    closed = sorted(world.below.keys() - world.readable)
    for name in closed:
        graph.nodes[name].record_type = held_type
    named = [*world.roots, *rng.sample(closed, min(len(closed), 1)), *(["nobody"] if rng.random() < 0.2 else [])]
    rng.shuffle(named)
    named = named or ["nobody"]
    reach = rng.choice([["tracker"], ["tracker", "other"], ["tracker", "other"]])
    apps = rng.choice([None, None, ["tracker"], ["other"], ["tracker", "unknown"]])
    scope = set(reach) if apps is None else set(reach) & set(apps)
    depth = rng.randint(1, 5)
    where = {"inside": {"id": named[0], "depth": depth, "more_ids": named[1:]}}
    if rng.random() < 0.5:
        depth, where = 1, {"field": "parent", "in": named}
    entered = frozenset(n for n in world.readable if graph.nodes[n].record_type == held_type)
    held = together(World(world.below, entered, [r for r in world.roots if app[r] in scope]), depth)
    cap = rng.choice([10_000, 10_000, 1, 2, 4])
    graph.links = [(a, b, "LINKED_TO") for a in app for b in app if a != b and rng.random() < 0.1]
    dropped = {n for n in named if n not in world.readable or app[n] not in scope}
    describe = ["content_state"] if rng.random() < 0.3 else []
    counted = {n for n in held if app[n] in scope}
    archived = set() if describe else {n for n in counted if graph.nodes[n].content_state == "archived"}
    return Asked(graph, where, reach, apps, cap, describe, counted - archived, archived, dropped)


@pytest.mark.usefixtures("_inside_registered")
async def test_a_query_counts_what_each_named_record_holds_alone() -> None:
    async def answer(ask: Asked, where: dict[str, Any]) -> RecordQueryResult:
        return await run_record_query(
            ask.graph, context(*ask.reach), RecordQuery.model_validate({"where": [where], "limit": 50, "describe": ask.describe}),
            apps=ask.apps, walk_node_cap=ask.cap)

    whole = nested = cut = pointed = archived = 0
    for seed in range(600):
        ask = asked(random.Random(seed))
        result = await answer(ask, ask.where)
        got, why = set(result.matched_ids), (f"seed {seed}", ask)
        assert set(ask.graph.facts_read) <= ask.graph.readable, why
        assert got <= ask.want and result.total == len(got), why
        # Fewer than the rule says only when a cap cut the walk, and then the answer says so.
        assert got == ask.want or (ask.cap < 10_000 and (result.approximate or result.stopped_before_any)), why
        assert result.archived_not_counted == len(ask.archived) or (ask.cap < 10_000 and (
            result.approximate or result.stopped_before_any)), why
        for unsaid in ask.dropped | (ask.graph.nodes.keys() - ask.graph.readable):
            assert not any(re.search(rf"\b{unsaid}\b", note) for note in result.notes), why
        for note in result.notes:
            if said := re.search(r"^Record (\w+) has no sub-items you can open; it links to (\d+) ", note):
                assert (await answer(ask, {"linked_to": {"ids": [said[1]]}})).total == int(said[2]), why
                pointed += len(ask.dropped) > 0
        archived += bool(got) and bool(ask.archived)
        whole += bool(got) and got == ask.want
        nested += bool(got & set(ask.graph.nodes) & {ask.where.get("inside", {}).get("id"), *ask.where.get("in", ())})
        cut += got != ask.want
    assert min(whole, nested, cut, pointed, archived) >= 10, (whole, nested, cut, pointed, archived)


@pytest.mark.usefixtures("_inside_registered")
async def test_the_question_a_pointer_gives_finds_as_many_records_as_it_says() -> None:
    """Both pointers, over the same graphs: archived records are left out of the number as they are of the answer, also
    when the question that found nothing had a condition on the state, which the pointer's question does not repeat."""
    said = {(kind, narrowed): 0 for kind in ("links to", "has") for narrowed in (False, True)}
    current = {"field": "content_state", "in": ["current"]}
    for seed in range(600):
        ask = asked(random.Random(seed))

        async def answer(*where: dict[str, Any], ask: Asked = ask) -> RecordQueryResult:
            return await run_record_query(ask.graph, context(*ask.reach), RecordQuery.model_validate(
                {"where": where, "limit": 50, "describe": ask.describe}), apps=ask.apps)

        for name in sorted(ask.graph.nodes):
            questions = [{"linked_to": {"ids": [name]}}, {"inside": {"id": name}}]
            for where, narrowed in itertools.product(questions, (False, True)):
                for note in (await answer(where, *([current] if narrowed else []))).notes:
                    if (hint := re.search(r"^Record (\w+) has no .*; it (links to|has) (\d+) ", note)) is None:
                        continue
                    asks = {"links to": {"linked_to": {"ids": [hint[1]]}}, "has": {"inside": {"id": hint[1], "depth": 1}}}
                    assert (await answer(asks[hint[2]])).total == int(hint[3]), (f"seed {seed}", note, ask)
                    said[hint[2], narrowed] += 1
    assert min(said.values()) > 50, said
