"""The connector enumeration (``_get_virtual_ids_for_connector``) returns the same records as an independent walk of the
world, on Neo4j and ArangoDB, whatever the shape of the world and however small the statements are bounded.

Neo4j reads the walk a level at a time in bounded statements (``common/inheritance_walk.py``): worlds are generated from a
seed, and run again with the bounds cut to a few nodes so every chunk and page boundary is crossed. The oracle is a plain
breadth-first walk over the generated world, not either backend's query. A mover and a re-granter running during the walk
may not drop a record that qualified for the whole walk (``test_a_record_that_qualifies_throughout_survives_writers``).

Requires the graph stack of docker-compose.integration.graph-db.yml (NEO4J_IT_URI, ARANGO_IT_URL), like its neighbour
test_connector_search_access.py, whose provider fixtures it reuses.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.services.graph_db.common.inheritance_walk import WalkBounds
from app.services.graph_db.interface.graph_db_provider import ACCESS_WALK_MAX_DEPTH
from tests.integration.graph_db.test_connector_search_access import (  # noqa: F401 - fixtures
    ORG,
    _clean_arango,
    arango_provider,
    neo4j_provider,
)

# Its own limit: each Neo4j seed runs six plan combinations, past pytest.ini's 30 s on a loaded host (CI runs it at 300 s).
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(900)]

LABELS = {"users": "User", "records": "Record", "recordGroups": "RecordGroup", "groups": "Group"}
REL = {"permission": "PERMISSION", "inheritPermissions": "INHERIT_PERMISSIONS", "nodeRelations": "NODE_RELATION"}
TINY = WalkBounds(frontier_chunk=2, child_page=3)  # every chunk and page boundary is crossed on a world of a few dozen nodes
ONE = WalkBounds(frontier_chunk=1, child_page=1)  # a page of one: a cursor that does not advance never ends
SEEDS = range(12)


@dataclass
class World:
    run: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    nodes: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    edges: list[tuple[str, tuple[str, str], tuple[str, str], dict[str, Any]]] = field(default_factory=list)
    children: dict[str, list[str]] = field(default_factory=dict)  # parent key -> child keys (inheritance)
    grants: list[str] = field(default_factory=list)  # keys the user is granted, directly or through the group
    qualifies: set[str] = field(default_factory=set)  # record keys a search may return
    deleted: set[str] = field(default_factory=set)  # record keys in the trash: the walk does not go on below them

    @property
    def app(self) -> str:
        return f"{self.run}-app"

    @property
    def user_id(self) -> str:
        return f"{self.run}-uid"

    def vrid(self, key: str) -> str:
        return f"{key}-vr"

    def add_node(self, coll: str, key: str, **props: object) -> None:
        self.nodes.append((coll, key, props))

    def inherit(self, child: str, parent: str, child_coll: str = "records", parent_coll: str = "records") -> None:
        self.edges.append(("inheritPermissions", (child_coll, child), (parent_coll, parent), {}))
        # the hierarchy edge beside it, as a connector writes it: the walk goes down only where check_access can climb back up
        self.edges.append(("nodeRelations", (parent_coll, parent), (child_coll, child), {"relationshipType": "PARENT_CHILD"}))
        self.children.setdefault(parent, []).append(child)

    def expected(self, depth: int = ACCESS_WALK_MAX_DEPTH) -> dict[str, str]:
        """vrid -> record id of every qualifying record within ``depth`` inheritance steps below a granted node, never through a deleted
        one (check_access does not climb through it, so the walk does not go down into it)."""
        seen, level = set(self.grants), list(self.grants)
        for _ in range(depth):
            level = [c for p in level for c in self.children.get(p, ()) if c not in seen and c not in self.deleted]
            seen.update(level)
        return {self.vrid(k): k for k in sorted(seen & self.qualifies)}


def build_world(seed: int, *, group_roots: bool = False, shared: bool = True, below_deleted: bool = True) -> World:
    """A random world; with ``group_roots`` every granted root is a record group (the shape every connector writes); without
    ``shared`` no record has two parents and there is no cycle; without ``below_deleted`` a deleted record has no children
    (PostgreSQL does not walk through one, as Neo4j and ArangoDB do)."""
    rnd = random.Random(seed)
    w = World()
    p = w.run
    w.add_node("users", f"{p}-u", userId=w.user_id, orgId=ORG)
    w.add_node("groups", f"{p}-g", orgId=ORG, connectorId=w.app)
    w.edges.append(("permission", ("users", f"{p}-u"), ("groups", f"{p}-g"), {"type": "USER", "role": "READER"}))

    def record(key: str, status: str = "COMPLETED", deleted: bool = False, vrid: bool = True) -> None:
        props = {"orgId": ORG, "connectorId": w.app, "origin": "CONNECTOR", "recordName": key, "isDeleted": deleted, "indexingStatus": status}
        if vrid:
            props["virtualRecordId"] = w.vrid(key)
        w.add_node("records", key, **props)
        if deleted:
            w.deleted.add(key)
        if status == "COMPLETED" and not deleted and vrid:
            w.qualifies.add(key)

    n = 0

    def grow(parent: str, depth: int) -> None:
        nonlocal n
        if depth == 0:
            return
        for _ in range(rnd.randint(1, 4)):
            n += 1
            key = f"{p}-r{n}"
            status = rnd.choices(["COMPLETED", "FAILED", "QUEUED"], [8, 1, 1])[0]
            deleted = rnd.random() < 0.05
            record(key, status, deleted=deleted, vrid=rnd.random() > 0.05)
            w.inherit(key, parent)
            if rnd.random() < 0.6 and (below_deleted or not deleted):
                grow(key, depth - 1)

    for t in range(rnd.randint(2, 4)):
        root_is_group = rnd.random() < 0.5 or group_roots
        root = f"{p}-root{t}"
        if root_is_group:
            w.add_node("recordGroups", root, orgId=ORG, connectorId=w.app)
        else:
            record(root)
        granted = t != 0 or True
        if granted and t < 3:
            via_group = rnd.random() < 0.5
            holder = (("groups", f"{p}-g") if via_group else ("users", f"{p}-u"))
            w.edges.append(("permission", holder, ("recordGroups" if root_is_group else "records", root), {"type": "GROUP" if via_group else "USER", "role": "READER"}))
            w.grants.append(root)
        # a root's tree hangs off the group or record; the root itself is the seed
        grow_root = root
        n_before = n
        for _ in range(1):
            for _c in range(rnd.randint(1, 3)):
                n += 1
                key = f"{p}-r{n}"
                record(key)
                w.inherit(key, grow_root, parent_coll="recordGroups" if root_is_group else "records")
                grow(key, rnd.randint(1, 4))
        assert n > n_before
    # a record with two parents and a cycle between two records: the walk visits each once and ends
    keys = [k for c, k, _ in w.nodes if c == "records"]
    if shared and len(keys) > 6:
        a, b = rnd.sample(keys, 2)
        if a not in w.children.get(b, ()):
            w.inherit(a, b)
        w.inherit(b, a) if rnd.random() < 0.3 else None
    return w


async def seed_neo4j(provider: Any, w: World) -> None:  # noqa: ANN401
    for coll, key, props in w.nodes:
        await provider.client.execute_query(
            f"CREATE (n:{LABELS[coll]}) SET n = $props", parameters={"props": {**props, "id": key, "itRun": w.run}}
        )
    for coll, (fc, fk), (tc, tk), props in w.edges:
        await provider.client.execute_query(
            f"MATCH (a:{LABELS[fc]} {{id: $f}}), (b:{LABELS[tc]} {{id: $t}}) CREATE (a)-[r:{REL[coll]}]->(b) SET r = $props",
            parameters={"f": fk, "t": tk, "props": props},
        )


async def clean_neo4j(provider: Any, w: World) -> None:  # noqa: ANN401
    await provider.client.execute_query("MATCH (n {itRun: $r}) DETACH DELETE n", parameters={"r": w.run})


async def seed_arango(provider: Any, w: World) -> None:  # noqa: ANN401
    for coll, key, props in w.nodes:
        await provider.http_client.execute_aql(
            f"INSERT MERGE(@props, {{_key: @k, itRun: @r}}) INTO {coll}", bind_vars={"props": props, "k": key, "r": w.run}
        )
    for coll, (fc, fk), (tc, tk), props in w.edges:
        await provider.http_client.execute_aql(
            f"INSERT MERGE(@props, {{_from: @f, _to: @t, itRun: @r}}) INTO {coll}",
            bind_vars={"props": props, "f": f"{fc}/{fk}", "t": f"{tc}/{tk}", "r": w.run},
        )


async def found(provider: Any, w: World) -> dict[str, str]:  # noqa: ANN401
    return await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True)


class _Contract:
    seed = None
    clean = None
    bounds: list[WalkBounds | None] = [None]
    join_mins: list[int | None] = [None]

    @pytest.mark.parametrize("seed", SEEDS)
    async def test_the_enumeration_equals_an_independent_walk(self, provider: Any, seed: int) -> None:  # noqa: ANN401
        w = build_world(seed)
        await type(self).seed(provider, w)
        try:
            for join_min in self.join_mins:
                for bounds in self.bounds:
                    self.apply(provider, bounds, join_min)
                    assert await found(provider, w) == w.expected(), f"seed {seed} bounds {bounds} join min {join_min}"
        finally:
            self.apply(provider, None)
            await type(self).clean(provider, w)

    def apply(self, provider: Any, bounds: WalkBounds | None, join_min: int | None = None) -> None:  # noqa: ANN401
        """The Neo4j provider bounds its statements and chooses its children plan by a threshold; ArangoDB has no such knob."""


class TestNeo4jEnumerationContract(_Contract):
    seed = staticmethod(seed_neo4j)
    clean = staticmethod(clean_neo4j)
    bounds = [None, TINY, ONE]
    join_mins = [None, 0]  # 0: every parent with children on both sides takes the set plan, which small worlds otherwise never reach

    @pytest.fixture
    def provider(self, neo4j_provider: Any) -> Any:  # noqa: ANN401, F811
        return neo4j_provider

    def apply(self, provider: Any, bounds: WalkBounds | None, join_min: int | None = None) -> None:  # noqa: ANN401
        provider._enumeration_bounds = bounds or type(provider)._enumeration_bounds
        provider._walk_join_min = type(provider)._walk_join_min if join_min is None else join_min

    async def test_a_leaf_under_two_parents_is_one_dated_row_and_one_map_entry(self, provider: Any) -> None:  # noqa: ANN401
        """Each parent's read returns the leaf again; the answer has it once, with or without dates."""
        w = World()
        w.add_node("users", f"{w.run}-u", userId=w.user_id, orgId=ORG)
        for g in ("g1", "g2"):
            w.add_node("recordGroups", f"{w.run}-{g}", orgId=ORG, connectorId=w.app)
            w.edges.append(("permission", ("users", f"{w.run}-u"), ("recordGroups", f"{w.run}-{g}"), {"type": "USER", "role": "READER"}))
        w.add_node("records", f"{w.run}-r", orgId=ORG, connectorId=w.app, origin="CONNECTOR", isDeleted=False, indexingStatus="COMPLETED",
                   virtualRecordId=f"{w.run}-vr", sourceCreatedAtTimestamp=5, sourceLastModifiedTimestamp=6)
        w.inherit(f"{w.run}-r", f"{w.run}-g1", parent_coll="recordGroups")
        w.inherit(f"{w.run}-r", f"{w.run}-g2", parent_coll="recordGroups")
        await seed_neo4j(provider, w)
        try:
            rows = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True, with_dates=True)
            assert [(r.virtual_id, r.record_id) for r in rows] == [(f"{w.run}-vr", f"{w.run}-r")]
            assert await found(provider, w) == {f"{w.run}-vr": f"{w.run}-r"}
        finally:
            await clean_neo4j(provider, w)

    async def test_shared_content_names_the_smallest_reachable_record_and_never_an_unreachable_one(self, provider: Any) -> None:  # noqa: ANN401
        """One content (one virtualRecordId) under two record groups the user is granted, at two depths, and under a third group
        the user is not granted, there with the smallest record id of all. The walk returns the smallest record it reached (not
        the first it read), the same on every run and at every statement bound, and nothing of the group it did not reach."""
        w = World()
        p = w.run
        shared, unreachable_only = f"{p}-shared-vr", f"{p}-rx-vr"
        w.add_node("users", f"{p}-u", userId=w.user_id, orgId=ORG)
        for g in ("g1", "g2", "g3"):
            w.add_node("recordGroups", f"{p}-{g}", orgId=ORG, connectorId=w.app)
        for g in ("g1", "g2"):
            w.edges.append(("permission", ("users", f"{p}-u"), ("recordGroups", f"{p}-{g}"), {"type": "USER", "role": "READER"}))

        def record(key: str, vrid: str, parent: str, parent_coll: str = "recordGroups") -> None:
            w.add_node("records", f"{p}-{key}", orgId=ORG, connectorId=w.app, origin="CONNECTOR", recordName=key, isDeleted=False,
                       indexingStatus="COMPLETED", virtualRecordId=vrid, sourceCreatedAtTimestamp=5, sourceLastModifiedTimestamp=6)
            w.inherit(f"{p}-{key}", f"{p}-{parent}", parent_coll=parent_coll)

        # The smallest reachable id is the deepest (the walk reads it last, a level below the others) and written last.
        record("r3", shared, "g1")
        record("r2", shared, "g2")
        record("r1", shared, "r2", parent_coll="records")
        record("r0", shared, "g3")  # the smallest id of all, under the group the user is not granted
        record("rx", unreachable_only, "g3")
        await seed_neo4j(provider, w)
        try:
            for bounds in (None, TINY, ONE):
                self.apply(provider, bounds)
                for _ in range(5):
                    assert await found(provider, w) == {shared: f"{p}-r1"}, f"bounds {bounds}"
                rows = await provider._get_virtual_ids_for_connector(w.user_id, ORG, w.app, None, raise_on_error=True, with_dates=True)
                assert sorted(r.record_id for r in rows) == [f"{p}-r1", f"{p}-r2", f"{p}-r3"], f"bounds {bounds}"
        finally:
            self.apply(provider, None)
            await clean_neo4j(provider, w)

    async def test_a_record_that_qualifies_throughout_survives_writers(self, provider: Any) -> None:  # noqa: ANN401
        """movers and re-granters run between the statements of one walk; whatever qualified before the walk and after
        it is returned, and a record that qualified at neither is not."""
        w = build_world(3)
        await seed_neo4j(provider, w)
        stable = set(w.expected().values())
        movable = sorted(k for k in stable if k not in w.grants)[:6]
        decoy = f"{w.run}-decoy"
        await provider.client.execute_query(
            "CREATE (:Record {id: $d, orgId: $o, connectorId: $c, indexingStatus: 'COMPLETED', isDeleted: false, virtualRecordId: $v, itRun: $r})",
            parameters={"d": decoy, "o": ORG, "c": w.app, "v": f"{decoy}-vr", "r": w.run},
        )
        stop = asyncio.Event()

        async def churn() -> None:
            # re-parent each movable record between two parents the user can reach, and back, as fast as possible
            parents = [w.grants[0], w.grants[-1]]
            flip = 0
            while not stop.is_set():
                for key in movable:
                    await provider.client.execute_query(
                        "MATCH (r:Record {id: $k})-[e:INHERIT_PERMISSIONS]->() DELETE e "
                        "WITH r MATCH (p {id: $p}) CREATE (r)-[:INHERIT_PERMISSIONS]->(p)",
                        parameters={"k": key, "p": parents[flip % 2]},
                    )
                flip += 1

        provider._enumeration_bounds = TINY
        task = asyncio.create_task(churn())
        try:
            results = [await found(provider, w) for _ in range(5)]
        finally:
            stop.set()
            await task
            provider._enumeration_bounds = type(provider)._enumeration_bounds
        try:
            # The App `check_access` climbs to; the world's hierarchy edges are the ones it was seeded with (the churn does not touch them).
            q = provider.client.execute_query
            await q("CREATE (:App {id: $a, type: 'CONNECTOR', isActive: true, orgId: $o, itRun: $r})", parameters={"a": w.app, "o": ORG, "r": w.run})
            await q("MATCH (u:User {id: $u}), (a:App {id: $a}) CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(a)", parameters={"u": f"{w.run}-u", "a": w.app})
            for root in {k for c, k, _ in w.nodes if c == "recordGroups"} | set(w.grants):
                await q("MATCH (a:App {id: $a}), (c {id: $c}) CREATE (a)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(c)", parameters={"a": w.app, "c": root})
            user_key = f"{w.run}-u"

            async def checked(ids: set[str]) -> set[str]:
                return set((await provider.check_access(user_key, ORG, node_ids=sorted(ids))).node_ids)

            admitted = await checked(set(w.qualifies))  # what the access check admits of every record the world has
            assert admitted, "the access check admits nothing in this world: the comparison below would prove nothing"
            for got in results:
                # final hits = what the access check admits among them: the walk is a prefilter and loses nothing it admits
                # that no writer touched, and the check admits nothing the world does not
                rid_of = {v: k for k, v in ((k, w.vrid(k)) for k in w.qualifies)}
                hits = await checked({rid_of[v] for v in got if v in rid_of})
                assert hits <= admitted
                assert {k for k in admitted if _still_reachable(w, k, set(movable))} <= hits
            final = await found(provider, w)  # the writers are done: the walk and the check agree on what remains
            assert admitted <= {rid_of[v] for v in final}
            hits_by_vrid = {w.vrid(k) for k in w.qualifies}
            for got in results:
                # every record not touched by the movers was permitted throughout, so it must be there
                untouched = {w.vrid(k) for k in stable - set(movable) if _still_reachable(w, k, set(movable))}
                assert untouched <= set(got)
                assert w.vrid(decoy) not in got
                assert set(got) <= hits_by_vrid  # nothing outside the world's qualifying records
        finally:
            await clean_neo4j(provider, w)


def _still_reachable(w: World, key: str, moving: set[str]) -> bool:
    """Whether ``key`` stays below a grant whichever way the movers are parented: no mover on its path to a grant."""
    parents: dict[str, list[str]] = {}
    for parent, kids in w.children.items():
        for kid in kids:
            parents.setdefault(kid, []).append(parent)
    stack, seen = [key], set()
    while stack:
        node = stack.pop()
        if node in w.grants:
            return True
        if node in seen or node in moving:
            continue
        seen.add(node)
        stack += parents.get(node, [])
    return False


class TestArangoEnumerationContract(_Contract):
    seed = staticmethod(seed_arango)
    clean = staticmethod(_clean_arango)

    @pytest.fixture
    def provider(self, arango_provider: Any) -> Any:  # noqa: ANN401, F811
        return arango_provider
