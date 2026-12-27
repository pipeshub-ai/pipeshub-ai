"""The plans of the Neo4j connector walk's children read, on a real Neo4j: each returns exactly the children ``check_access`` can climb
back from, and costs what it is meant to.

``_get_virtual_ids_for_connector`` reads a parent's children by one of three plans its two degrees choose (``_CYPHER_WALK_CHILDREN``:
the set of its hierarchy children, or the inheritance side, or the hierarchy side), and a parent with more than a page of children by
pages of candidates from its smaller side (``_CYPHER_WALK_CHILD_PAGE``). Small worlds would take only one plan and no page, so every
world here runs with the set threshold at its default and at 0 (``_walk_join_min``) and with the statements bounded by default, to pages
of 3 and to pages of 1 (``_enumeration_bounds``).

* Every world holds, beside each parent's readable children, the children the walk must not enter: inheritance only, hierarchy only,
  a hierarchy edge of another type, a rule that stops inheritance, deleted, and below each of them a readable grandchild. Two oracles:
  a breadth-first walk of the world by the hop rule, and the read pinned to every record, which climbs from the records up by
  ``_CYPHER_WALK_UP_HOP``.
* A negative control per predicate per plan, and one for the guards and one for the page count, each a copy of the statement with one
  test removed: each must make a world fail.
* Cost, from PROFILE of the statement the provider sends: the set plan reads at most 12 store records per child and expands no child
  twice, and its server time grows linearly with the parent (a list scan in its place is caught); a paged parent whose children mostly
  fail the rule or have one edge only costs one statement, and at most one read per returned child more than the paged read it replaced.

Runs in backend-matrix on the Neo4j graph job (the module name). Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD. Supported: Neo4j 5.26
community, slotted runtime, as CI pins it.
"""

from __future__ import annotations

import os
import random
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.common.inheritance_walk import WalkBounds
from app.services.graph_db.interface.graph_db_provider import ACCESS_WALK_MAX_DEPTH
from app.services.graph_db.neo4j import neo4j_provider as np
from tests.integration.graph_db.test_connector_search_access import ORG, neo4j_provider  # noqa: F401 - fixture

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(900)]

TINY = WalkBounds(frontier_chunk=2, child_page=3)
ONE = WalkBounds(frontier_chunk=1, child_page=1)
JOIN_MINS = [None, 0]  # None: the class default
BOUNDS = [None, TINY, ONE]
PLANS = [pytest.param(j, b, id=f"join{'-default' if j is None else j}-{'default' if b is None else f'page{b.child_page}'}")
         for j in JOIN_MINS for b in BOUNDS]

ADMITS = {"PARENT_CHILD", "ATTACHMENT"}
PASSES = {None, "OPEN", "STRICT"}


@dataclass
class World:
    run: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)  # key -> props (with "label")
    inherits: list[tuple[str, str]] = field(default_factory=list)  # (child, parent)
    hierarchy: list[tuple[str, str, str]] = field(default_factory=list)  # (parent, child, relationshipType)
    seed: str = ""

    @property
    def app(self) -> str:
        return f"{self.run}-app"

    @property
    def user_id(self) -> str:
        return f"{self.run}-uid"

    def key(self, name: str) -> str:
        return f"{self.run}-{name}"

    def record(self, name: str, **props: Any) -> str:  # noqa: ANN401
        k = self.key(name)
        self.nodes[k] = {"label": "Record", "id": k, "orgId": ORG, "connectorId": self.app, "origin": "CONNECTOR", "isDeleted": False,
                         "indexingStatus": "COMPLETED", "virtualRecordId": f"{k}-vr", **props}
        return k

    def group(self, name: str) -> str:
        k = self.key(name)
        self.nodes[k] = {"label": "RecordGroup", "id": k, "orgId": ORG, "connectorId": self.app}
        return k

    def link(self, child: str, parent: str, *edges: str) -> None:
        """``inh`` an inheritance edge, any other a hierarchy edge of that type, from the parent."""
        for e in edges:
            if e == "inh":
                self.inherits.append((child, parent))
            else:
                self.hierarchy.append((parent, child, e))

    def walked_from(self, parent: str) -> list[str]:
        """The children of ``parent`` the hop rule lets the walk go on to."""
        kids = [c for c, p in self.inherits if p == parent]
        ok = {c for p, c, t in self.hierarchy if p == parent and t in ADMITS}
        return [c for c in dict.fromkeys(kids) if c in ok and self.nodes[c].get("isDeleted") is not True
                and self.nodes[c].get("accessRule") in PASSES]

    def expected(self) -> dict[str, str]:
        seen, level = {self.seed}, [self.seed]
        for _ in range(ACCESS_WALK_MAX_DEPTH):
            level = [c for p in level for c in self.walked_from(p) if c not in seen]
            seen.update(level)
        return {n["virtualRecordId"]: k for k in seen if (n := self.nodes[k])["label"] == "Record"
                and n.get("indexingStatus") == "COMPLETED" and n.get("isDeleted") is not True and n.get("virtualRecordId")}

    def degrees(self, parent: str) -> tuple[int, int]:
        return sum(p == parent for _, p in self.inherits), sum(p == parent for p, _, _ in self.hierarchy)


def family(w: World, parent: str, tag: str, *, more_inherit_only: int = 0, more_hierarchy_only: int = 0) -> None:
    """Beside three readable children of ``parent``, every child the walk must not enter (each with a readable grandchild the walk
    must not reach), and children joined twice. Twelve inheritance and twelve hierarchy edges before the padding."""
    for name, edges, props in (
        ("open", ("inh", "PARENT_CHILD"), {"accessRule": "OPEN"}),
        ("strict", ("inh", "ATTACHMENT"), {"accessRule": "STRICT"}),
        ("norule", ("inh", "PARENT_CHILD"), {}),
        ("inhonly", ("inh",), {}),
        ("hieronly", ("PARENT_CHILD",), {}),
        ("sibling", ("inh", "SIBLING"), {}),
        ("restricted", ("inh", "PARENT_CHILD"), {"accessRule": "RESTRICTED"}),
        ("pag", ("inh", "PARENT_CHILD"), {"accessRule": "PARENT_AND_GRANT"}),
        ("deleted", ("inh", "PARENT_CHILD"), {"isDeleted": True}),
        ("dblinh", ("inh", "inh", "PARENT_CHILD"), {}),
        ("dblhier", ("inh", "PARENT_CHILD", "ATTACHMENT"), {}),
        ("queued", ("inh", "PARENT_CHILD"), {"indexingStatus": "QUEUED"}),  # walked below, not a result
    ):
        child = w.record(f"{tag}-{name}", **props)
        w.link(child, parent, *edges)
        if name not in ("open", "norule", "dblinh"):
            w.link(w.record(f"{tag}-{name}-kid"), child, "inh", "PARENT_CHILD")
    for i in range(more_inherit_only):
        w.link(w.record(f"{tag}-pad-i{i}"), parent, "inh")
    for i in range(more_hierarchy_only):
        w.link(w.record(f"{tag}-pad-h{i}"), parent, "PARENT_CHILD")


def plan_world() -> World:
    """A seed group with a family, and under it four folders whose degrees take each plan: equal degrees (the set plan at threshold
    0, the inheritance side above it, paged from the inheritance side), more hierarchy children (the inheritance side), many more
    inheritance children (the hierarchy side, paged from it), and one more inheritance child than hierarchy children (the set plan at
    0, the hierarchy side above it, paged from it)."""
    w = World()
    w.seed = w.group("seed")
    family(w, w.seed, "g")
    for tag, pads in (("even", {}), ("hier", {"more_hierarchy_only": 8}), ("inh", {"more_inherit_only": 40}),
                      ("plus", {"more_inherit_only": 1})):
        folder = w.group(f"f-{tag}") if tag == "even" else w.record(f"f-{tag}")
        w.link(folder, w.seed, "inh", "PARENT_CHILD")
        family(w, folder, tag, **pads)
    return w


def middle_page_world(*, from_inheritance: bool) -> tuple[World, int]:
    """One paged parent (pages of 3) whose middle page of candidates all lack the other edge. With ``from_inheritance`` the candidates
    are its inheritance children (it has as many hierarchy children: three of them hierarchy only); without, its hierarchy children
    (it has one inheritance child more: four of them inheritance only). The ids are only known once the nodes exist, so the edges that
    decide the pages are added by ``middle_page_edges`` after the nodes are loaded."""
    w = World()
    w.seed = w.group("seed")
    for i in range(9):
        w.record(f"c{i}")
    for i in range(3 if from_inheritance else 4):
        w.link(w.record(f"decoy{i}"), w.seed, "PARENT_CHILD" if from_inheritance else "inh")
    return w, 9


async def middle_page_edges(provider: Any, w: World, eids: dict[str, str], *, from_inheritance: bool) -> None:  # noqa: ANN401
    """The nine candidates in the walk's order (node id as a string): pages 1 and 3 get both edges, page 2 only the candidate side."""
    ordered = sorted((w.key(f"c{i}") for i in range(9)), key=lambda k: eids[k])
    for pos, child in enumerate(ordered):
        both = pos < 3 or pos >= 6
        w.link(child, w.seed, *(("inh", "PARENT_CHILD") if both else (("inh",) if from_inheritance else ("PARENT_CHILD",))))
    await load_edges(provider, w, eids)


async def load(provider: Any, w: World) -> dict[str, str]:  # noqa: ANN401
    q = provider.client.execute_query
    await q("CREATE (u:User {id: $k, userId: $u, orgId: $o, itRun: $r})", parameters={"k": w.key("u"), "u": w.user_id, "o": ORG, "r": w.run})
    eids: dict[str, str] = {}
    for label in ("Record", "RecordGroup"):
        rows = [{k: v for k, v in n.items() if k != "label"} | {"itRun": w.run} for n in w.nodes.values() if n["label"] == label]
        for start in range(0, len(rows), 5000):
            got = await q(f"UNWIND $rows AS row CREATE (n:{label}) SET n = row RETURN row.id AS id, elementId(n) AS eid",
                          parameters={"rows": rows[start:start + 5000]})
            eids.update({g["id"]: g["eid"] for g in got})
    await q("MATCH (u:User {id: $u}), (g:RecordGroup {id: $g}) CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(g)",
            parameters={"u": w.key("u"), "g": w.seed})
    await load_edges(provider, w, eids)
    return eids


async def load_edges(provider: Any, w: World, eids: dict[str, str]) -> None:  # noqa: ANN401
    q = provider.client.execute_query
    inh = [{"f": eids[c], "t": eids[p]} for c, p in w.inherits]
    hier = [{"f": eids[p], "t": eids[c], "ty": t} for p, c, t in w.hierarchy]
    for start in range(0, max(len(inh), len(hier)), 5000):
        await q("UNWIND $rows AS e MATCH (a) WHERE elementId(a) = e.f MATCH (b) WHERE elementId(b) = e.t CREATE (a)-[:INHERIT_PERMISSIONS]->(b)",
                parameters={"rows": inh[start:start + 5000]})
        await q("UNWIND $rows AS e MATCH (a) WHERE elementId(a) = e.f MATCH (b) WHERE elementId(b) = e.t "
                "CREATE (a)-[:NODE_RELATION {relationshipType: e.ty}]->(b)", parameters={"rows": hier[start:start + 5000]})


async def clean(provider: Any, w: World) -> None:  # noqa: ANN401
    await provider.client.execute_query("MATCH (n {itRun: $r}) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS",
                                        parameters={"r": w.run})


class Plan:
    """Sets the walk's threshold and bounds on the provider for the length of a ``with``."""

    def __init__(self, provider: Any, join_min: int | None, bounds: WalkBounds | None) -> None:  # noqa: ANN401
        self.provider, self.join_min, self.bounds = provider, join_min, bounds

    def __enter__(self) -> None:
        if self.join_min is not None:
            self.provider._walk_join_min = self.join_min
        if self.bounds is not None:
            self.provider._enumeration_bounds = self.bounds

    def __exit__(self, *exc: object) -> None:
        vars(self.provider).pop("_walk_join_min", None)
        vars(self.provider).pop("_enumeration_bounds", None)


async def findings(provider: Any, w: World, label: str) -> list[str]:  # noqa: ANN401
    """Where the walk differs from the hop rule's walk of the world, or from the read climbing from every record up."""
    want = w.expected()
    got = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True)
    out = []
    if got != want:
        out.append(f"{label}: walk extra {sorted(set(got) - set(want))} missing {sorted(set(want) - set(got))}")
    vrids = [n["virtualRecordId"] for n in w.nodes.values() if n.get("virtualRecordId")]
    pinned = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True, virtual_record_ids=vrids)
    if pinned != want:
        out.append(f"{label}: read up extra {sorted(set(pinned) - set(want))} missing {sorted(set(want) - set(pinned))}")
    dated = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True, with_dates=True)
    if {r.record_id for r in dated} != set(want.values()):
        out.append(f"{label}: dated rows {sorted({r.record_id for r in dated} ^ set(want.values()))} differ")
    return out


@pytest.fixture(autouse=True)
def _pinned_reads(neo4j_provider: Any) -> None:  # noqa: ANN401, F811
    """The shared fixture builds the provider without its constructor; the pinned read's hinted statements need the sets it keeps."""
    vars(neo4j_provider).setdefault("_index_online", set())
    vars(neo4j_provider).setdefault("_hint_indexes_missing", set())


@pytest.fixture(scope="module")
async def plans(neo4j_provider: Any) -> AsyncIterator[World]:  # noqa: ANN401, F811
    w = plan_world()
    await load(neo4j_provider, w)
    yield w
    await clean(neo4j_provider, w)


async def test_the_plan_world_reaches_every_plan() -> None:
    """The degrees the worlds are built to: without them the controls below would have nothing to catch."""
    w = plan_world()

    def by_set(di: int, dh: int, join_min: int) -> bool:
        return di >= join_min and dh * 2 <= di * 3 and di < dh * 4

    folders = [w.key(f"f-{t}") for t in ("even", "hier", "inh", "plus")]
    shapes = {f: w.degrees(f) for f in [w.seed, *folders]}
    assert all(di > TINY.child_page for di, _ in shapes.values())  # every parent is paged at pages of 3 and 1
    assert {by_set(*shapes[f], 0) for f in folders} == {True, False}
    assert not any(by_set(*d, np.Neo4jProvider._walk_join_min) for d in shapes.values())
    assert {di <= dh for di, dh in shapes.values()} == {True, False}  # both arms below the set threshold, both paged sides


@pytest.mark.parametrize(("join_min", "bounds"), PLANS)
async def test_every_plan_walks_exactly_the_children_the_check_can_climb_back_from(
    neo4j_provider: Any, plans: World, join_min: int | None, bounds: WalkBounds | None  # noqa: ANN401, F811
) -> None:
    with Plan(neo4j_provider, join_min, bounds):
        found = await findings(neo4j_provider, plans, "plans")
    assert not found, "\n".join(found)


@pytest.mark.parametrize("from_inheritance", [True, False], ids=["candidates-inheritance", "candidates-hierarchy"])
@pytest.mark.parametrize("join_min", JOIN_MINS, ids=["join-default", "join0"])
async def test_a_page_whose_candidates_all_lack_the_other_edge_does_not_end_the_walk(
    neo4j_provider: Any, from_inheritance: bool, join_min: int | None  # noqa: ANN401, F811
) -> None:
    """Pages of 3: the middle page's candidates all lack the other edge. The walk returns the third page. (Cannot be red before this
    change, which counted only the passing children; the page-count control below is red.)"""
    w, _ = middle_page_world(from_inheritance=from_inheritance)
    eids = await load(neo4j_provider, w)
    try:
        await middle_page_edges(neo4j_provider, w, eids, from_inheritance=from_inheritance)
        di, dh = w.degrees(w.seed)
        assert (di <= dh) is from_inheritance and di > TINY.child_page
        assert len(w.expected()) == 6
        with Plan(neo4j_provider, join_min, TINY):
            found = await findings(neo4j_provider, w, "middle page")
        assert not found, "\n".join(found)
    finally:
        await clean(neo4j_provider, w)


# ---- more worlds, each walked on every plan and compared with the default plan -------------------------------------------------

TWO = WalkBounds(frontier_chunk=3, child_page=2)
ALIKE = [(j, b) for j in JOIN_MINS for b in [*BOUNDS, TWO]]
SEED = int(os.environ.get("WALK_PLAN_SEED", "236135757"))  # a failing draw reruns with the seed it prints


async def every_plan_alike(provider: Any, w: World, label: str, **kw: Any) -> list[str]:  # noqa: ANN401
    """The world's findings on every plan (no filter), and every plan's answer for ``kw`` against the default plan's."""
    def read() -> Any:  # noqa: ANN401
        return provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, kw.get("metadata_filters"), kw.get("time_range"),
                                                       raise_on_error=True, with_dates=kw.get("with_dates", False))

    def norm(rows: Any) -> Any:  # noqa: ANN401
        return sorted((r.virtual_id, r.record_id, r.created, r.updated, r.origin) for r in rows) if kw.get("with_dates") else rows

    want = norm(await read())
    out = []
    for j, b in ALIKE:
        with Plan(provider, j, b):
            if not kw:
                out += await findings(provider, w, f"{label} plan {j},{b}")
            got = norm(await read())
        if got != want:
            out.append(f"{label} plan {j},{b} {sorted(kw)}: {len(got)} rows against the default plan's {len(want)}")
    return out


def multi_level_world(rng: random.Random) -> World:
    """Four levels; each folder's padding picks its plan at random, and its edge to its parent is doubled or of either type."""
    w = World()
    w.seed = w.group("seed")
    family(w, w.seed, "g")
    pads = [{}, {"more_hierarchy_only": 8}, {"more_inherit_only": 40}, {"more_inherit_only": 1}, {"more_hierarchy_only": 1}]
    level = [w.seed]
    for depth in range(3):
        below = []
        for parent in level:
            for k in range(2):
                tag = f"l{depth}-{len(below)}-{k}"
                folder = w.record(f"f-{tag}", **rng.choice([{}, {"accessRule": "OPEN"}, {"accessRule": "STRICT"}]))
                w.link(folder, parent, *rng.choice([("inh", "PARENT_CHILD"), ("inh", "ATTACHMENT"), ("inh", "inh", "PARENT_CHILD"),
                                                    ("inh", "PARENT_CHILD", "PARENT_CHILD")]))
                family(w, folder, tag, **rng.choice(pads))
                below.append(folder)
        level = below[:3]
    return w


@pytest.mark.parametrize("draw", range(3))
async def test_a_multi_level_world_walks_alike_on_every_plan(neo4j_provider: Any, draw: int) -> None:  # noqa: ANN401, F811
    print(f"multi-level world: WALK_PLAN_SEED={SEED} draw {draw}")
    w = multi_level_world(random.Random(SEED * 31 + draw))
    await load(neo4j_provider, w)
    try:
        found = await every_plan_alike(neo4j_provider, w, f"multi-level seed {SEED} draw {draw}")
        assert not found, "\n".join(found[:30])
    finally:
        await clean(neo4j_provider, w)


async def test_children_joined_by_several_edges_walk_alike_on_every_plan(neo4j_provider: Any) -> None:  # noqa: ANN401, F811
    """Under parents of every plan shape: two inheritance and two qualifying hierarchy edges, a wrong-type second hierarchy edge, three
    hierarchy edges; their children joined by four edges."""
    w = World()
    w.seed = w.group("seed")
    for tag, pads in (("even", {}), ("hier", {"more_hierarchy_only": 8}), ("inh", {"more_inherit_only": 40}), ("plus", {"more_inherit_only": 1})):
        folder = w.record(f"f-{tag}")
        w.link(folder, w.seed, "inh", "PARENT_CHILD")
        family(w, folder, tag, **pads)
        for name, edges in (("dd1", ("inh", "inh", "PARENT_CHILD", "PARENT_CHILD")), ("dd2", ("inh", "inh", "PARENT_CHILD", "ATTACHMENT")),
                            ("dd3", ("inh", "inh", "SIBLING", "PARENT_CHILD")), ("dd4", ("inh", "PARENT_CHILD", "PARENT_CHILD", "ATTACHMENT"))):
            child = w.record(f"{tag}-{name}")
            w.link(child, folder, *edges)
            w.link(w.record(f"{tag}-{name}-kid"), child, "inh", "inh", "PARENT_CHILD", "ATTACHMENT")
    await load(neo4j_provider, w)
    try:
        found = await every_plan_alike(neo4j_provider, w, "several edges")
        assert not found, "\n".join(found[:30])
    finally:
        await clean(neo4j_provider, w)


@pytest.mark.parametrize("from_inheritance", [True, False], ids=["candidates-inheritance", "candidates-hierarchy"])
async def test_long_runs_of_pages_of_refused_candidates_walk_alike_on_every_plan(
    neo4j_provider: Any, from_inheritance: bool  # noqa: ANN401, F811
) -> None:
    """A paged parent whose candidates are refused (one edge only, or a rule that stops inheritance) but for the last three."""
    w = World()
    w.seed = w.group("seed")
    for i in range(30):
        w.link(w.record(f"lack{i}"), w.seed, "inh" if from_inheritance else "PARENT_CHILD")
    for i in range(30):
        w.link(w.record(f"rule{i}", accessRule="RESTRICTED"), w.seed, "inh", "PARENT_CHILD")
    for i in range(3):
        w.link(w.record(f"ok{i}"), w.seed, "inh", "PARENT_CHILD")
    for i in range(40):  # the other side larger, so the candidates come from the side named
        w.link(w.record(f"other{i}"), w.seed, "PARENT_CHILD" if from_inheritance else "inh")
    await load(neo4j_provider, w)
    try:
        di, dh = w.degrees(w.seed)
        assert (di <= dh) is from_inheritance
        found = await every_plan_alike(neo4j_provider, w, f"refused pages from_inheritance={from_inheritance}")
        assert not found, "\n".join(found[:30])
    finally:
        await clean(neo4j_provider, w)


@pytest.mark.parametrize("flip", ["to-hierarchy", "to-inheritance"])
async def test_a_side_flip_between_pages_finds_every_child_no_writer_touched(neo4j_provider: Any, flip: str) -> None:  # noqa: ANN401, F811
    """Pages of 3; after the first page a writer adds 20 children with one edge each, which flips the parent's smaller side. Every
    child no writer touched (9 with both edges) is found, and nothing the hop rule refuses."""
    w = World()
    w.seed = w.group("seed")
    stable = [w.record(f"s{i}") for i in range(9)]
    for c in stable:
        w.link(c, w.seed, "inh", "PARENT_CHILD")
    for i in range(2):  # the side opposite to the flip starts smaller
        w.link(w.record(f"pre{i}"), w.seed, "PARENT_CHILD" if flip == "to-hierarchy" else "inh")
    eids = await load(neo4j_provider, w)
    late = World(run=w.run)
    for i in range(20):
        late.link(late.record(f"late{i}"), w.seed, "inh" if flip == "to-hierarchy" else "PARENT_CHILD")
    pages: list[object] = []
    run = neo4j_provider.client.execute_query

    async def writer_after_the_first_page(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        rows = await run(query, *a, **k)
        if np._CYPHER_WALK_CHILD_PAGE in query:
            pages.append((k.get("parameters") or {}).get("after"))
            if len(pages) == 1:
                fresh = [{k2: v for k2, v in n.items() if k2 != "label"} | {"itRun": w.run} for n in late.nodes.values()]
                got = await run("UNWIND $rows AS row CREATE (n:Record) SET n = row RETURN row.id AS id, elementId(n) AS eid", parameters={"rows": fresh})
                await load_edges(neo4j_provider, late, eids | {g["id"]: g["eid"] for g in got})
        return rows

    try:
        neo4j_provider.client.execute_query = writer_after_the_first_page
        with Plan(neo4j_provider, None, TINY):
            got = await neo4j_provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True)
    finally:
        neo4j_provider.client.execute_query = run
    try:
        assert len(pages) >= 2
        want = {f"{k}-vr": k for k in stable}
        assert got == want, f"extra {sorted(set(got) - set(want))} missing {sorted(set(want) - set(got))}"
    finally:
        await clean(neo4j_provider, w)


async def test_filters_a_time_range_and_dates_inside_every_plan_answer_as_the_default_plan(neo4j_provider: Any) -> None:  # noqa: ANN401, F811
    """2,500 readable and 500 restricted children with UUID virtual record ids and the source dates, a third of them in a department:
    a metadata filter, a time range and the dates, on the set plan, both arms and pages."""
    w = World()
    w.seed = w.group("seed")
    for i in range(3000):
        k = w.record(f"c{i}", **({"accessRule": "RESTRICTED"} if i >= 2500 else {}))
        w.nodes[k] |= {"virtualRecordId": str(uuid.uuid4()), "sourceCreatedAtTimestamp": 1_700_000_000_000 + i,
                       "sourceLastModifiedTimestamp": 1_700_000_000_500 + i, "sourceTimestampOrigin": "source"}
        w.link(k, w.seed, "inh", "PARENT_CHILD")
    await load(neo4j_provider, w)
    q = neo4j_provider.client.execute_query
    await q("CREATE (d:Departments {departmentName: 'walk-dept', itRun: $r})", parameters={"r": w.run})
    await q("MATCH (d:Departments {itRun: $r}) MATCH (r:Record {itRun: $r}) WHERE toInteger(split(r.id, '-c')[1]) % 3 = 0 "
            "CREATE (r)-[:BELONGS_TO_DEPARTMENT]->(d)", parameters={"r": w.run})
    try:
        found = []
        for kw in ({"metadata_filters": {"departments": ["walk-dept"]}},
                   {"time_range": {"source_created_after_ms": 1_700_000_000_600, "source_created_before_ms": 1_700_000_002_000}},
                   {"with_dates": True},
                   {"with_dates": True, "time_range": {"source_created_after_ms": 1_700_000_001_000},
                    "metadata_filters": {"departments": ["walk-dept"]}}):
            found += await every_plan_alike(neo4j_provider, w, "filters", **kw)
        assert not found, "\n".join(found[:30])
    finally:
        await clean(neo4j_provider, w)


# ---- negative controls: the statement with one test removed must fail a world --------------------------------------------------

H, RULE = np._WALK_HIERARCHY, np._WALK_RULE
# (name, module constant, text, replacement, join_min, bounds, world)
CONTROLS = [
    ("set-hierarchy-type", "_CYPHER_WALK_CHILDREN", f"(kh_h) WHERE {H} WITH", "(kh_h) WHERE true WITH", 0, None, "plans"),
    ("set-rule", "_CYPHER_WALK_CHILDREN", f"WHERE {RULE} AND r IN kh_hier", "WHERE true AND r IN kh_hier", 0, None, "plans"),
    ("set-membership", "_CYPHER_WALK_CHILDREN", " AND r IN kh_hier", "", 0, None, "plans"),
    ("inheritance-side-rule", "_CYPHER_WALK_CHILDREN", f"(r) WHERE {RULE} AND EXISTS {{ (p)-[kh_wh", "(r) WHERE true AND EXISTS { (p)-[kh_wh",
     None, None, "plans"),
    ("inheritance-side-hierarchy", "_CYPHER_WALK_CHILDREN", f" AND EXISTS {{ (p)-[kh_wh:NODE_RELATION]->(r) WHERE {H} }} RETURN", " RETURN",
     None, None, "plans"),
    ("inheritance-side-hierarchy-type", "_CYPHER_WALK_CHILDREN", f"->(r) WHERE {H} }} RETURN", "->(r) WHERE true } RETURN", None, None, "plans"),
    ("hierarchy-side-type", "_CYPHER_WALK_CHILDREN", f"(r) WHERE {H} AND {RULE} AND EXISTS", f"(r) WHERE true AND {RULE} AND EXISTS",
     None, None, "plans"),
    ("hierarchy-side-rule", "_CYPHER_WALK_CHILDREN", f"WHERE {H} AND {RULE} AND EXISTS", f"WHERE {H} AND true AND EXISTS", None, None, "plans"),
    ("hierarchy-side-inheritance", "_CYPHER_WALK_CHILDREN", " AND EXISTS { (r)-[:INHERIT_PERMISSIONS]->(p) } RETURN", " RETURN",
     None, None, "plans"),
    ("guards", "_CYPHER_WALK_CHILDREN", "AND kh_di <= kh_dh", "AND kh_di < kh_dh", None, None, "plans"),
    ("page-from-inheritance-rule", "_CYPHER_WALK_CHILD_PAGE", f"$after AND {RULE} RETURN r UNION", "$after RETURN r UNION", None, TINY, "plans"),
    ("page-from-inheritance-hierarchy", "_CYPHER_WALK_CHILD_PAGE", f"THEN EXISTS {{ (p)-[kh_wh:NODE_RELATION]->(r) WHERE {H} }} ELSE",
     "THEN true ELSE", None, TINY, "plans"),
    ("page-from-inheritance-hierarchy-type", "_CYPHER_WALK_CHILD_PAGE", f"->(r) WHERE {H} }} ELSE", "->(r) WHERE true } ELSE", None, TINY, "plans"),
    ("page-from-hierarchy-type", "_CYPHER_WALK_CHILD_PAGE", f"$after AND {H} AND {RULE}", f"$after AND true AND {RULE}", None, TINY, "plans"),
    ("page-from-hierarchy-rule", "_CYPHER_WALK_CHILD_PAGE", f"AND {H} AND {RULE} RETURN r }}", f"AND {H} RETURN r }}", None, TINY, "plans"),
    ("page-from-hierarchy-inheritance", "_CYPHER_WALK_CHILD_PAGE", "ELSE EXISTS { (r)-[:INHERIT_PERMISSIONS]->(p) } END", "ELSE true END",
     None, TINY, "plans"),
    ("page-counts-passing-children", "_WALK_PAGE_COUNTED", np._WALK_PAGE_COUNTED, "count(r) AS count, max(elementId(r)) AS last, ",
     None, TINY, "middle-inheritance"),
    ("page-counts-passing-children", "_WALK_PAGE_COUNTED", np._WALK_PAGE_COUNTED, "count(r) AS count, max(elementId(r)) AS last, ",
     None, TINY, "middle-hierarchy"),
]


@pytest.mark.parametrize(("name", "constant", "text", "replacement", "join_min", "bounds", "world"),
                         [pytest.param(*c, id=f"{c[0]}-{c[6]}") for c in CONTROLS])
async def test_negative_control_a_statement_without_one_of_its_tests_fails_a_world(
    neo4j_provider: Any, plans: World, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401, F811
    name: str, constant: str, text: str, replacement: str, join_min: int | None, bounds: WalkBounds | None, world: str,
) -> None:
    original = getattr(np, constant)
    assert original.count(text) == 1, f"{name}: the control's text is not in {constant} exactly once"
    w = plans
    if world != "plans":
        from_inheritance = world == "middle-inheritance"
        w, _ = middle_page_world(from_inheritance=from_inheritance)
        eids = await load(neo4j_provider, w)
        await middle_page_edges(neo4j_provider, w, eids, from_inheritance=from_inheritance)
    try:
        with Plan(neo4j_provider, join_min, bounds):
            assert not await findings(neo4j_provider, w, "unchanged")
            monkeypatch.setattr(np, constant, original.replace(text, replacement))
            found = await findings(neo4j_provider, w, name)
        assert found, f"{name}: the statement without that test still walks every world right; the world cannot tell"
    finally:
        monkeypatch.setattr(np, constant, original)
        if w is not plans:
            await clean(neo4j_provider, w)


# ---- cost, from the statements the provider sends ---------------------------------------------------------------------------------

# The children reads this walk replaced (frozen copies, with no filter and no dates), the reference the paged and failing-rule bounds are
# measured against.
_REPLACED_CHILDREN = (
    "CALL (p) { WITH p, COUNT { (p)<-[:INHERIT_PERMISSIONS]-() } <= COUNT { (p)-[:NODE_RELATION]->() } AS kh_up CALL (p, kh_up) { "
    f"WITH p, kh_up WHERE kh_up MATCH (p)<-[:INHERIT_PERMISSIONS]-(r) WHERE elementId(r) > $after AND {RULE}"
    f" AND EXISTS {{ (p)-[kh_wh:NODE_RELATION]->(r) WHERE {H} }} RETURN r UNION "
    f"WITH p, kh_up WHERE NOT kh_up MATCH (p)-[kh_wh:NODE_RELATION]->(r) WHERE elementId(r) > $after AND {H} AND {RULE}"
    " AND EXISTS { (r)-[:INHERIT_PERMISSIONS]->(p) } RETURN r } RETURN r } "
)
_REPLACED_MATCHES = ("r:Record AND r.connectorId = $connectorId AND (r.indexingStatus = $completedStatus OR r.hasIndexedCopy = true) AND "
                     "(r.isDeleted IS NULL OR r.isDeleted = false OR NOT r.isDeleted IN [true, false]) AND r.virtualRecordId IS NOT NULL "
                     "AND r.id IS NOT NULL ")


def _replaced(counted: str) -> str:
    return (f"collect(CASE WHEN d = 0 AND ({_REPLACED_MATCHES}) THEN [r.virtualRecordId, r.id] END) AS leaves, "
            f"collect(CASE WHEN d > 0 THEN [elementId(r), ({_REPLACED_MATCHES}), d, r.virtualRecordId, r.id] END) AS inner").join(
        (f"WITH r, COUNT {{ (r)<-[:INHERIT_PERMISSIONS]-() }} AS d RETURN {counted}", ""))


REPLACED_UNPAGED = f"UNWIND $ids AS pid MATCH (p) WHERE elementId(p) = pid {_REPLACED_CHILDREN}" + _replaced("")
REPLACED_PAGED = (f"UNWIND $ids AS pid MATCH (p) WHERE elementId(p) = pid {_REPLACED_CHILDREN}WITH r ORDER BY elementId(r) LIMIT $page "
                  + _replaced("count(r) AS count, max(elementId(r)) AS last, "))


@dataclass
class Profiled:
    hits: int
    rows: dict[str, int]  # operator -> rows it produced, over the plan
    server_ms: int
    result: list[dict[str, Any]]


def _plan_rows(plan: Any, out: dict[str, int]) -> int:  # noqa: ANN401
    op = str(plan["operatorType"]).split("@")[0]
    out[op] = out.get(op, 0) + int(plan.get("rows") or 0)
    return int(plan.get("dbHits") or 0) + sum(_plan_rows(c, out) for c in plan.get("children", []))


async def profile(provider: Any, query: str, params: dict[str, Any]) -> Profiled:  # noqa: ANN401
    async with provider.client.driver.session(database=provider.client.database) as session:
        result = await session.run("PROFILE " + query, params)
        rows = await result.data()
        summary = await result.consume()
    ops: dict[str, int] = {}
    hits = _plan_rows(summary.profile, ops)
    return Profiled(hits, ops, int(summary.result_available_after or 0) + int(summary.result_consumed_after or 0), rows)


class Sent:
    """The statements a provider call sends, with their parameters."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        self.provider, self.run, self.statements = provider, provider.client.execute_query, []

    def __enter__(self) -> Sent:
        async def spy(query: str, parameters: dict[str, Any] | None = None, *a: Any, **k: Any) -> Any:  # noqa: ANN401
            self.statements.append((query, dict(parameters or {})))
            return await self.run(query, parameters, *a, **k)

        self.provider.client.execute_query = spy
        return self

    def __exit__(self, *exc: object) -> None:
        self.provider.client.execute_query = self.run

    def children(self, *, paged: bool) -> list[tuple[str, dict[str, Any]]]:
        marker = np._CYPHER_WALK_CHILD_PAGE if paged else np._CYPHER_WALK_CHILDREN
        return [s for s in self.statements if marker in s[0]]


def flat_world(readable: int, *, crowd: int = 0, crowd_props: dict[str, Any] | None = None, crowd_edges: tuple[str, ...] = ()) -> World:
    """A seed group with ``readable`` children of both edges and ``crowd`` children the walk must not return."""
    w = World()
    w.seed = w.group("seed")
    for i in range(readable):
        w.link(w.record(f"r{i}"), w.seed, "inh", "PARENT_CHILD")
    for i in range(crowd):
        w.link(w.record(f"x{i}", **(crowd_props or {})), w.seed, *crowd_edges)
    return w


async def walked(provider: Any, w: World, bounds: WalkBounds | None = None) -> tuple[dict[str, str], Sent]:  # noqa: ANN401
    with Plan(provider, None, bounds), Sent(provider) as sent:
        got = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True)
    return got, sent


def _base_params(w: World) -> dict[str, Any]:
    return {"userId": w.user_id, "orgId": ORG, "connectorId": w.app, "completedStatus": "COMPLETED"}


PAGE = WalkBounds(frontier_chunk=1000, child_page=1000)


@pytest.mark.parametrize(("crowd", "props", "edges"), [
    pytest.param(3000, {}, ("inh",), id="inheritance-only"),
    pytest.param(3000, {"accessRule": "RESTRICTED"}, ("inh", "PARENT_CHILD"), id="rule-restricted"),
    pytest.param(3000, {"isDeleted": True}, ("inh", "PARENT_CHILD"), id="deleted"),
])
async def test_a_paged_parent_whose_children_mostly_cannot_be_read_costs_one_statement(
    neo4j_provider: Any, crowd: int, props: dict[str, Any], edges: tuple[str, ...]  # noqa: ANN401, F811
) -> None:
    """300 readable children among 3,300, pages of 1,000: one paged statement, as the read it replaced, and at most one store read per
    returned child more than it (the rule's ``isDeleted`` is read again for the result)."""
    w = flat_world(300, crowd=crowd, crowd_props=props, crowd_edges=edges)
    eids = await load(neo4j_provider, w)
    try:
        got, sent = await walked(neo4j_provider, w, PAGE)
        assert got == w.expected() and len(got) == 300
        pages = sent.children(paged=True)
        assert len(pages) == 1, f"{len(pages)} paged statements for one parent of 300 readable children"
        mine = await profile(neo4j_provider, *pages[0])
        before = await profile(neo4j_provider, REPLACED_PAGED, _base_params(w) | {"ids": [eids[w.seed]], "after": "", "page": PAGE.child_page})
        print(f"paged {crowd} refused: {len(pages)} statement, reads {mine.hits} against {before.hits} before")
        assert mine.hits <= before.hits + len(got), f"reads {mine.hits} against {before.hits} before (+{len(got)} allowed)"
    finally:
        await clean(neo4j_provider, w)


async def test_negative_control_paging_before_the_rule_costs_a_statement_per_page_of_refused_children(
    neo4j_provider: Any, monkeypatch: pytest.MonkeyPatch  # noqa: ANN401, F811
) -> None:
    """The paged read with the rule tested on the page instead of the candidates: the 3,000 refused children are paged over."""
    text = np._CYPHER_WALK_CHILD_PAGE
    broken = (text.replace(f"$after AND {RULE} RETURN r UNION", "$after RETURN r UNION").replace(f"AND {H} AND {RULE} RETURN r }}", f"AND {H} RETURN r }}")
              .replace("[r IN kh_cs WHERE CASE", f"[r IN kh_cs WHERE {RULE} AND CASE"))
    assert broken.count(RULE) == 1
    monkeypatch.setattr(np, "_CYPHER_WALK_CHILD_PAGE", broken)
    w = flat_world(300, crowd=3000, crowd_props={"accessRule": "RESTRICTED"}, crowd_edges=("inh", "PARENT_CHILD"))
    await load(neo4j_provider, w)
    try:
        got, sent = await walked(neo4j_provider, w, PAGE)
        assert got == w.expected()
        assert len(sent.children(paged=True)) > 1
    finally:
        await clean(neo4j_provider, w)


async def test_a_failing_rule_crowd_on_the_set_plan_costs_at_most_two_reads_a_child_more_than_before(neo4j_provider: Any) -> None:  # noqa: ANN401, F811
    """1,000 readable children and 5,000 refused ones with both edges (half restricted, half deleted): the set plan, unpaged.
    The accepted trade: the hierarchy chain is read for children the rule refuses."""
    w = flat_world(1000)
    for i in range(5000):
        w.link(w.record(f"x{i}", **({"accessRule": "RESTRICTED"} if i % 2 else {"isDeleted": True})), w.seed, "inh", "PARENT_CHILD")
    eids = await load(neo4j_provider, w)
    try:
        got, sent = await walked(neo4j_provider, w)
        assert got == w.expected() and len(got) == 1000
        mine = await profile(neo4j_provider, *sent.children(paged=False)[0])
        before = await profile(neo4j_provider, REPLACED_UNPAGED, _base_params(w) | {"ids": [eids[w.seed]], "after": ""})
        children = 6000
        print(f"set plan, failing-rule crowd: {mine.hits / children:.2f} reads a child against {before.hits / children:.2f} before")
        assert mine.hits / children <= before.hits / children + 2, f"{mine.hits / children:.2f} reads a child against {before.hits / children:.2f}"
    finally:
        await clean(neo4j_provider, w)


async def _set_plan_profile(provider: Any, children: int) -> tuple[Profiled, int]:  # noqa: ANN401
    w = flat_world(children)
    await load(provider, w)
    try:
        got, sent = await walked(provider, w)
        assert len(got) == children
        statement = sent.children(paged=False)[0]
        runs = [await profile(provider, *statement) for _ in range(3)]
        return runs[0], min(r.server_ms for r in runs)
    finally:
        await clean(provider, w)


async def test_the_set_plan_reads_each_child_once_and_grows_linearly(neo4j_provider: Any) -> None:  # noqa: ANN401, F811
    """5,000 and 10,000 children of one parent, both edges: at most 12 store reads a child; no child is expanded into or sought by id (the
    plan has such operators for the other arms, which produce no rows); and doubling the parent less than triples the server time."""
    small, small_ms = await _set_plan_profile(neo4j_provider, 5000)
    big, big_ms = await _set_plan_profile(neo4j_provider, 10000)
    print(f"set plan: {small.hits / 5000:.2f} / {big.hits / 10000:.2f} reads a child, server {small_ms} / {big_ms} ms at 5,000 / 10,000")
    for children, p in ((5000, small), (10000, big)):
        assert p.hits / children <= 12, f"{p.hits / children:.2f} reads a child at {children}"
        assert p.rows.get("Expand(Into)", 0) == 0, p.rows
        assert p.rows.get("NodeByElementIdSeek", 0) <= 1, p.rows
    assert big_ms < 3 * max(small_ms, 1), f"server time {small_ms} ms at 5,000 children, {big_ms} ms at 10,000"


async def test_negative_control_a_list_scan_in_place_of_the_set_grows_with_the_square(
    neo4j_provider: Any, monkeypatch: pytest.MonkeyPatch  # noqa: ANN401, F811
) -> None:
    """A scan of the list for each child (a form the planner cannot turn into the set lookup): the same reads a child, so only the
    scaling clause can see it."""
    text = np._CYPHER_WALK_CHILDREN
    monkeypatch.setattr(np, "_CYPHER_WALK_CHILDREN", text.replace(" AND r IN kh_hier", " AND reduce(kh_in = false, kh_x IN kh_hier | kh_in OR kh_x = r)"))
    _, small_ms = await _set_plan_profile(neo4j_provider, 5000)
    _, big_ms = await _set_plan_profile(neo4j_provider, 10000)
    print(f"list scan control: server {small_ms} / {big_ms} ms at 5,000 / 10,000")
    assert big_ms >= 3 * max(small_ms, 1), f"server time {small_ms} ms at 5,000 children, {big_ms} ms at 10,000: the control is not caught"
