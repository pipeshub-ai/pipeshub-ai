"""A record's descendants, a group's records and the levels under a parent read from the typed graph (``kg.hierarchy``) equal the walk's.

Every world of the permission corpus and of the generated worlds is stored, given file types, copied into kg and promoted; then ``get_records_by_parent_record``,
``get_records_by_record_group`` and ``get_node_depths_batch`` are asked about every node with the read switch off (the walk) and on: the same answers, in the same order. The rest of
the file breaks one thing at a time (a second parent, an organisation, a missing path, another connector, the connector's state) and holds the answer to the walk's, and checks the
plans of the statements.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app.plugins.telemetry.modules import kg_metrics
from app.services.graph_db.postgres.kg import drainer, restamp
from app.services.graph_db.postgres.kg import hierarchy as kg_hier
from tests.permissions import gen
from tests.permissions.graph import Namespace
from tests.permissions.scenario import load_all
from tests.support import plan_gate

from .pg_support import new_org
from .test_conformance import CHUNK, PgLayer
from .test_kg_derivation import ctx, edge
from .test_kg_read import KgLayer, _admin, _bound, _hex, _switch, flip

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]

WORLDS = 8           # generated worlds per generator
TYPES = """INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT org_id, 'files', 'f-' || id, jsonb_build_object('id', 'f-' || id, 'isFile', abs(hashtext(id)) % 5 <> 0)
    FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND abs(hashtext(id)) % 7 <> 0;
  INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) SELECT org_id, 'isOfType', 'records', substr(id, 3), 'files', id
    FROM graph.nodes WHERE org_id = $1 AND coll = 'files'"""


class Tally:
    def __init__(self) -> None:
        self.c: Counter = Counter()

    def inc(self, *labels: str, value: int = 1) -> None:
        self.c[labels] += value


@pytest.fixture(autouse=True)
def _ids_only(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads are compared by the ids they select (what kg changes); the typed records built from them are the walk's code either way."""
    async def page(ids: list[str], _transaction: str | None) -> list[SimpleNamespace]:
        return [SimpleNamespace(id=i) for i in ids]
    monkeypatch.setattr(pg_provider, "_records_page", page)


@pytest.fixture
def tally(monkeypatch: pytest.MonkeyPatch) -> Tally:
    t = Tally()
    monkeypatch.setattr(kg_metrics.HIERARCHY, "inc", t.inc)
    return t


async def _types(org: str) -> None:
    """A file type for most records (some not a file, some with no type: the group listing leaves both out), before the copy."""
    for sql in TYPES.split(";"):
        await _admin(sql, org)


class HierLayer(KgLayer):
    async def preload(self, worlds) -> None:
        new = [w for w in dict.fromkeys(worlds) if w not in self._prefix]
        await PgLayer.preload(self, new)
        for w in new:
            org = _hex(Namespace(self._prefix[w]).org)
            await _types(org)
            done, total = await flip(self._db, org)
            self.promoted.update(promoted=done, connectors=total)


@pytest.fixture
async def layer(pg_provider, pg_db) -> AsyncIterator[HierLayer]:
    lay = HierLayer(pg_provider, pg_db)
    yield lay
    await lay.release(list(lay._prefix))


async def _both(org: str, call) -> tuple[Any, Any]:
    with _switch("0"), _bound(org):
        walk = await call()
    with _switch(None), _bound(org):
        got = await call()
    return walk, got


def _ids(records: list) -> list[str]:
    return [r.id for r in records]


async def _compare(prov, layer: HierLayer, world, tag: str) -> list[str]:
    """Every read of every node, walk against kg; the differences."""
    ns = await layer._ns(world)
    org = _hex(ns.org)
    diffs: list[str] = []
    records = [n for n in world.nodes if n.kind == "record"]
    viewers = [None, *(ns.id(u) for u in world.users()[:1])]

    async def same(what: str, call) -> None:
        walk, got = await _both(org, call)
        if walk != got:
            diffs.append(f"{tag} {what}: walk {walk} kg {got}")
    for n in [n for n in world.nodes if n.kind != "app" and n.connector]:
        nid, cid = ns.id(n.id), ns.id(n.connector)
        for depth in (-1, 1):
            for user in viewers if depth == -1 else [None]:
                if n.kind == "record":
                    await same(f"by_parent {n.id} {depth} {user}", lambda nid=nid, cid=cid, d=depth, u=user: _p(prov.get_records_by_parent_record(nid, cid, org, d, u)))
                else:
                    await same(f"by_group {n.id} {depth} {user}", lambda nid=nid, cid=cid, d=depth, u=user: _p(prov.get_records_by_record_group(nid, cid, org, d, u)))
        await same(f"page {n.id}", lambda nid=nid, cid=cid: _p(prov.get_records_by_parent_record(nid, cid, org, -1, None, limit=2, offset=1)))
    for n in world.nodes:
        ptype = {"app": "app", "group": "recordGroup", "record": None}[n.kind]
        for depth in (3,):
            ids = [ns.id(r.id) for r in records if r.connector == (n.id if n.kind == "app" else n.connector)]      # the records of the parent's connector, as a listing asks
            await same(f"depths {n.id} {depth}", lambda nid=ns.id(n.id), t=ptype, d=depth, ids=ids: prov.get_node_depths_batch(nid, ids, d, t))
    return diffs


async def _p(coro) -> list[str]:
    return _ids(await coro)


def _served(tally: Tally, what: str) -> int:
    return tally.c[(what, "kg")]


async def _gate(layer: HierLayer, prov, worlds: list, tag: str) -> list[str]:
    await layer.preload(worlds)
    diffs: list[str] = []
    for i, w in enumerate(worlds):
        diffs += await _compare(prov, layer, w, f"{tag}{i}")
    await layer.release(worlds)
    return diffs


async def test_the_corpus_read_from_kg_equals_the_walk(layer, pg_provider, tally) -> None:
    worlds = [s.final_world() for s in load_all()]
    diffs: list[str] = []
    for start in range(0, len(worlds), CHUNK):
        diffs += await _gate(layer, pg_provider, worlds[start:start + CHUNK], f"corpus{start}x")
    assert diffs == [], "\n".join(diffs[:20])
    assert all(_served(tally, w) for w in ("by_parent", "by_group", "depths")), dict(tally.c)      # one side answering nothing would prove nothing


@pytest.mark.parametrize("kind", sorted(gen.GENERATORS))
async def test_generated_worlds_read_from_kg_equal_the_walk(layer, pg_provider, tally, kind, monkeypatch) -> None:
    # The projection refuses the INHERITED access rule only the adversarial generator writes (no connector does): such a world is never served by kg and would compare the walk
    # with itself. It is generated without it, as the knowledge-hub conformance suite does.
    from tests.permissions.gen import adversarial
    monkeypatch.setattr(adversarial, "RULES", [r for r in adversarial.RULES if r != "INHERITED"])
    diffs = await _gate(layer, pg_provider, gen.generate(kind, gen.seeds()[0], WORLDS), f"{kind}x")
    assert diffs == [], "\n".join(diffs[:20])
    assert _served(tally, "by_parent") and _served(tally, "depths"), dict(tally.c)


# The walk's level reads before they went upwards from the asked ids: down from every member of the parent (every record of a group, of every group of a connector), then cut
# to the asked ids. Kept to hold the upward reads to the same answers.
LEGACY_DEPTHS = {
    "app": """WITH RECURSIVE w(id, lvl) AS (
          SELECT s.id, 1 FROM (SELECT b.from_id AS id FROM graph.nodes g JOIN graph.edges b ON b.org_id = g.org_id AND b.coll = 'belongsTo'
              AND b.to_coll = 'recordGroups' AND b.to_id = g.id AND b.from_coll = 'records'
            WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.doc->>'connectorId' = $2 AND NOT coalesce((g.doc->>'isDeleted')::boolean, false)
            UNION SELECT b.from_id FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.to_coll = 'apps' AND b.to_id = $2
              AND b.from_coll = 'records') s
          UNION SELECT nx.to_id, w.lvl + 1 FROM w JOIN LATERAL (SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
              AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.from_id = w.id AND e.to_coll = 'records') nx ON true
          WHERE w.lvl <= $4)
        SELECT id, min(lvl) AS lvl FROM w WHERE id = ANY($3::text[]) GROUP BY id""",
    "recordGroup": """WITH RECURSIVE w(id, lvl) AS (
          SELECT b.from_id, 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.to_coll = 'recordGroups' AND b.to_id = $2
            AND b.from_coll = 'records'
          UNION SELECT nx.to_id, w.lvl + 1 FROM w JOIN LATERAL (SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
              AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.from_id = w.id AND e.to_coll = 'records') nx ON true
          WHERE w.lvl <= $4)
        SELECT id, min(lvl) AS lvl FROM w WHERE id = ANY($3::text[]) GROUP BY id""",
    None: """WITH RECURSIVE w(id, lvl) AS (SELECT $2::text, 0
          UNION SELECT nx.to_id, w.lvl + 1 FROM w JOIN LATERAL (SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
              AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.from_id = w.id AND e.to_coll = 'records') nx ON true
          WHERE w.lvl < $4)
        SELECT id, min(lvl) AS lvl FROM w WHERE id = ANY($3::text[]) AND lvl >= 1 GROUP BY id""",
}


async def _legacy_depths(db, org: str, parent_id: str, parent_type: str | None, ids: list[str], max_depth: int) -> dict[str, int]:
    safe = max(1, min(int(max_depth), 10))

    async def read(tx) -> dict[str, int]:
        return {r["id"]: int(r["lvl"]) for r in await tx.fetch(LEGACY_DEPTHS[parent_type], org, parent_id, ids, safe if parent_type is None else max(1, safe - 1))}
    with ctx(org):
        return await db.run(read)


async def _depth_diffs(layer: HierLayer, prov, db, worlds: list, tag: str) -> tuple[list[str], int]:
    await layer.preload(worlds)
    diffs, asked = [], 0
    for i, w in enumerate(worlds):
        ns = await layer._ns(w)
        org = _hex(ns.org)
        records = [n for n in w.nodes if n.kind == "record"]
        for n in w.nodes:
            ptype = {"app": "app", "group": "recordGroup", "record": None}[n.kind]
            ids = [ns.id(r.id) for r in records] + ["nope"]      # every record of the world (other connectors' too) and an id that is none
            for depth in (1, 2, 3, 6):
                with _switch("0"), _bound(org):
                    new = await prov.get_node_depths_batch(ns.id(n.id), ids, depth, ptype)
                old = await _legacy_depths(db, org, ns.id(n.id), ptype, ids, depth)
                asked += 1
                if new != old:
                    diffs.append(f"{tag}{i} {n.id} {ptype} {depth}: upward {new} downward {old}")
    await layer.release(worlds)
    return diffs, asked


async def test_the_upward_level_walk_answers_as_the_downward_one_did(layer, pg_provider, pg_db) -> None:
    """The walk's levels read upwards from the asked ids equal the levels it read downwards from the parent's members, for every node of the corpus and of the generated worlds
    as parent, at several depths: several parents at different depths (the shallowest wins either way), attachments, cycles, records of other connectors, deleted groups."""
    worlds = [s.final_world() for s in load_all()] + [w for kind in sorted(gen.GENERATORS) for w in gen.generate(kind, gen.seeds()[0], 2)]
    diffs, asked = [], 0
    for start in range(0, len(worlds), CHUNK):
        d, a = await _depth_diffs(layer, pg_provider, pg_db, worlds[start:start + CHUNK], f"w{start}x")
        diffs += d
        asked += a
    assert asked > 500 and diffs == [], "\n".join(diffs[:20])


async def test_a_node_with_parents_at_different_depths_takes_its_shallowest_level(pg_provider, pg_db) -> None:
    """c hangs under f (a member of g1, so level 2) and under a (level 2, f > a), and d under b (f > a > b > d) and straight under f too: the shallowest path counts, upwards
    as downwards, under the group, the connector and a record."""
    org = new_org()
    await _tree(pg_provider, pg_db, org, links=[edge("f", "records", "d", "records", relationshipType="ATTACHMENT"), edge("b", "records", "d", "records", relationshipType="PARENT_CHILD")])
    for parent, ptype in (("g1", "recordGroup"), ("app1", "app"), ("f", None), ("a", None)):
        with _switch("0"), _bound(org):
            new = await pg_provider.get_node_depths_batch(parent, list("fabcd"), 5, ptype)
        assert new == await _legacy_depths(pg_db, org, parent, ptype, list("fabcd"), 5), (parent, new)
    with _switch("0"), _bound(org):
        assert (await pg_provider.get_node_depths_batch("f", ["c", "d"], 5, None)) == {"c": 1, "d": 1}


async def _group_world(p, db, org: str, n: int) -> None:
    """app1 > g1 holding ``n`` records, each the parent of one more (2n records in all), and a record r above the ``n`` (no member)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "g1", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": f"{k}{i}", "recordName": f"{k}{i}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
                                    for i in range(n) for k in "mc"] + [{"_key": "r", "recordName": "r", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}],
                                   "records")
        await p.batch_create_edges([edge("g1", "recordGroups", "app1", "apps"), *(edge(f"m{i}", "records", "g1", "recordGroups") for i in range(n))], "belongsTo")
        await p.batch_create_edges([*(edge(f"m{i}", "records", f"c{i}", "records", relationshipType="PARENT_CHILD") for i in range(n)),
                                    *(edge("r", "records", f"m{i}", "records", relationshipType="PARENT_CHILD") for i in range(n))], "nodeRelations")


@pytest.mark.parametrize("parent, ptype, site", [("g1", "recordGroup", "group"), ("app1", "app", "app"), ("r", None, "record")])
async def test_the_level_walk_reads_about_the_asked_nodes_whatever_the_size_of_the_group(pg_provider, pg_db, monkeypatch, parent, ptype, site) -> None:
    """The walk's levels of ten records under a group (its connector, a record above them) of 200 and of 2,000 members: the buffers its statement reads (EXPLAIN ANALYZE,
    BUFFERS) are about the same at either size, read from the asked records upwards, not from every member of the parent down."""
    import os

    import asyncpg

    import app.core.db.uow as uow
    real = uow.Tx._run
    read = {}
    for n in (200, 2000):
        org = new_org()
        await _group_world(pg_provider, pg_db, org, n)
        ran = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            if f"get_node_depths_batch_{site} " in sql[:80]:      # the statement alone, not the settings around it
                ran.append((sql, args))
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        with _switch("0"), _bound(org):
            got = await pg_provider.get_node_depths_batch(parent, [f"c{i}" for i in range(10)], 3, ptype)
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert got == {f"c{i}": 2 for i in range(10)} and len(ran) == 1
        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            async with con.transaction():
                await con.execute("SET LOCAL enable_sort = off")      # as the walk reads it (hierarchy.DEPTHS_SORTS_OFF)
                plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + ran[0][0], *ran[0][1]))
        finally:
            await con.close()
        top = plan_gate.root(plan)
        read[n] = top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)
    assert read[2000] < read[200] * 1.5 + 50, read


async def test_a_level_walk_that_fails_retryably_is_retried_with_its_own_error(pg_provider, pg_db, monkeypatch) -> None:
    """The walk's level read fails once with a serialization failure (raised by the server, so the transaction aborts): the unit of work sees that error and runs the
    walk again, which answers. Nothing after the failed read runs in the aborted transaction, where it would fail too and put its own error in place of the retryable one."""
    import app.core.db.uow as uow
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    real = uow.Tx._run
    injected: list[str] = []

    async def failing(self, op, sql, *args, internal=False) -> object:
        if "get_node_depths_batch_group " in sql[:80] and not injected:
            injected.append(sql)
            return await real(self, "execute", "DO $$ BEGIN RAISE EXCEPTION 'injected' USING ERRCODE = '40001'; END $$", internal=True)
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", failing)
    with _switch("0"), _bound(org):
        got = await pg_provider.get_node_depths_batch("g1", list("fabcd"), 5, "recordGroup")
    assert injected and got == await _legacy_depths(pg_db, org, "g1", "recordGroup", list("fabcd"), 5) and got, got


# ---- one thing at a time -----------------------------------------------------------------------------------------------------------------------------------------------------------

async def _tree(p, db, org: str, *, extra: list[dict] | None = None, links: list[dict] | None = None) -> None:
    """app1 > g1 (group) holding f, g2 below g1 holding a, b, c and d; f > a > b (records), f > c, and c is a's child too (a second parent); every record a file."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}, {"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"} for g in ("g1", "g2")],
                                   "recordGroups")
        await p.batch_upsert_nodes([{"_key": r, "recordName": r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in "fabcd"]
                                   + (extra or []), "records")
        await p.batch_create_edges([edge("g1", "recordGroups", "app1", "apps"), edge("g2", "recordGroups", "g1", "recordGroups"),
                                    edge("f", "records", "g1", "recordGroups"),
                                    *(edge(r, "records", "g2", "recordGroups") for r in "abcd")], "belongsTo")
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in (("f", "a"), ("a", "b"), ("f", "c"), ("a", "c"))]
                                   + (links or []), "nodeRelations")
    await _types_all(org)
    await flip(db, org)


async def _types_all(org: str) -> None:
    await _admin("UPDATE graph.nodes SET doc = jsonb_set(doc, '{isFile}', 'true') WHERE org_id = $1 AND coll = 'files'", org)
    await _admin("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT org_id, 'files', 'f-' || id, jsonb_build_object('id', 'f-' || id, 'isFile', true) FROM graph.nodes n WHERE org_id = $1 AND coll = 'records'
        ON CONFLICT DO NOTHING""", org)
    await _admin("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) SELECT org_id, 'isOfType', 'records', id, 'files', 'f-' || id FROM graph.nodes
        WHERE org_id = $1 AND coll = 'records' ON CONFLICT DO NOTHING""", org)


async def _reads(p, org: str) -> dict[str, Any]:
    with ctx(org):
        return {"below_f": _ids(await p.get_records_by_parent_record("f", "app1", org, -1)), "below_a1": _ids(await p.get_records_by_parent_record("a", "app1", org, 1)),
                "group": _ids(await p.get_records_by_record_group("g1", "app1", org, -1)), "group0": _ids(await p.get_records_by_record_group("g1", "app1", org, 0)),
                "depth_app": await p.get_node_depths_batch("app1", list("fabcd"), 5, "app"), "depth_g1": await p.get_node_depths_batch("g1", list("fabcd"), 5, "recordGroup"),
                "depth_f": await p.get_node_depths_batch("f", list("fabcd"), 5, None)}


async def _walk_and_kg(p, org: str) -> tuple[dict, dict]:
    with _switch("0"):
        walk = await _reads(p, org)
    return walk, await _reads(p, org)


WHATS = ("by_parent", "by_group", "depths")


async def test_a_second_parent_is_followed_and_served(pg_provider, pg_db, tally) -> None:
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    walk, got = await _walk_and_kg(pg_provider, org)
    assert got == walk
    assert got["below_a1"] == ["a", "b", "c"] and got["below_f"] == ["a", "b", "c", "f"] and got["group"] == ["a", "b", "c", "d", "f"]
    assert got["depth_f"] == {"a": 1, "b": 2, "c": 1} and got["depth_g1"] == {"f": 1, "a": 2, "b": 3, "c": 2}
    assert all(_served(tally, w) for w in WHATS), dict(tally.c)


async def test_a_record_of_no_organisation_is_listed_and_one_of_another_is_not_as_by_the_walk(pg_provider, pg_db, tally) -> None:
    org = new_org()
    await _tree(pg_provider, pg_db, org, extra=[{"_key": "x", "recordName": "x", "connectorId": "app1", "orgId": new_org(), "recordType": "FILE"},
                                                 {"_key": "y", "recordName": "y", "connectorId": "app1", "recordType": "FILE"}],
                links=[edge("f", "records", k, "records", relationshipType="ATTACHMENT") for k in "xy"])
    with ctx(org):
        await pg_provider.batch_create_edges([edge(k, "records", "g1", "recordGroups") for k in "xy"], "belongsTo")
    await flip(pg_db, org)
    walk, got = await _walk_and_kg(pg_provider, org)
    assert got == walk and "y" in got["below_f"] and "x" not in got["below_f"] and "y" in got["group"]
    assert _served(tally, "by_parent") and _served(tally, "by_group"), dict(tally.c)


async def test_a_row_with_no_path_or_of_another_connector_or_a_connector_not_served_takes_the_walk(pg_provider, pg_db, tally) -> None:
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    walk, _ = await _walk_and_kg(pg_provider, org)
    await _admin("UPDATE kg.records SET path = NULL WHERE org_id = $1 AND id = 'b'", org)
    tally.c.clear()
    assert (await _walk_and_kg(pg_provider, org))[1] == walk
    assert tally.c[("by_parent", "reach")] and tally.c[("depths", "reach")] and not _served(tally, "by_parent"), dict(tally.c)

    await _admin("""UPDATE kg.records SET path = (SELECT p.path || int8send(p.sk) FROM kg.records p WHERE p.org_id = $1 AND p.id = 'a' AND p.coll = 3)
        WHERE org_id = $1 AND id = 'b' AND coll = 3""", org)
    await _admin("UPDATE kg.records SET app_sk = (SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app2') WHERE org_id = $1 AND id = 'b' AND coll = 3", org)
    tally.c.clear()
    assert (await _walk_and_kg(pg_provider, org))[1] == walk
    assert tally.c[("by_parent", "reach")] and not _served(tally, "by_parent"), dict(tally.c)

    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    tally.c.clear()
    assert (await _walk_and_kg(pg_provider, org))[1] == walk
    assert tally.c[("by_parent", "not_served")] and tally.c[("depths", "not_served")] and not any(_served(tally, w) for w in WHATS), dict(tally.c)


async def test_a_row_a_restamp_job_hides_takes_the_walk_while_the_rest_of_the_connector_is_served(pg_provider, pg_db, tally) -> None:
    """A rows job leaves its connector served: a read that passes the row it marks (whose path is the job's to rewrite) is the walk's, a read that does not is kg's."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    walk, _ = await _walk_and_kg(pg_provider, org)

    async def mark(tx) -> int:
        return await restamp.enqueue_rows(tx, org, {("records", "b")}, "reach", org_wide=True)
    with ctx(org):
        assert await pg_db.run(mark, write=True) == 1
    tally.c.clear()
    assert (await _walk_and_kg(pg_provider, org))[1] == walk
    assert tally.c[("by_parent", "reach")] and tally.c[("depths", "reach")] and not tally.c[("by_parent", "not_served")], dict(tally.c)
    tally.c.clear()
    below_c = await _both(org, lambda: _p(pg_provider.get_records_by_parent_record("c", "app1", org, -1)))
    assert below_c[0] == below_c[1] and _served(tally, "by_parent"), dict(tally.c)     # c's subtree does not pass b
    await restamp.run_jobs(pg_db, org, "w1")
    tally.c.clear()
    assert (await _walk_and_kg(pg_provider, org))[1] == walk
    assert all(_served(tally, w) for w in WHATS), dict(tally.c)


async def test_with_the_switch_off_or_in_a_callers_transaction_kg_is_not_read(pg_provider, pg_db, tally) -> None:
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    with _switch("0"), ctx(org):
        await pg_provider.get_records_by_parent_record("f", "app1", org, -1)
    with ctx(org):
        tid = await pg_provider.begin_transaction(read=[], write=["records"])
        try:
            await pg_provider.get_records_by_parent_record("f", "app1", org, -1, transaction=tid)
        finally:
            await pg_provider.rollback_transaction(tid)
    assert tally.c[("by_parent", "off")] == 2 and not _served(tally, "by_parent"), dict(tally.c)


async def test_a_change_waiting_in_the_log_takes_the_walk_until_it_is_drained(pg_provider, pg_db, tally, monkeypatch) -> None:
    """A child added after the copy is not in kg yet: the connector is not served until the drain has taken it, so the listing never misses it."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    monkeypatch.setenv("PG_KG_FLUSH", "async")       # the change stays in the log for the drain
    with ctx(org):
        await pg_provider.batch_upsert_nodes([{"_key": "e", "recordName": "e", "connectorId": "app1", "orgId": org, "recordType": "FILE"}], "records")
        await pg_provider.batch_create_edges([edge("b", "records", "e", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        got = _ids(await pg_provider.get_records_by_parent_record("f", "app1", org, -1))
    assert "e" in got and tally.c[("by_parent", "not_served")], dict(tally.c)


async def test_a_record_kg_cannot_hold_takes_the_walk(pg_provider, pg_db, tally) -> None:
    """A record whose id is longer than kg takes is not in kg: the walk lists it below a, in g2 and as the way down to z; kg sees a relation to a record it does not hold and hands
    each read to the walk, so the answers stay the walk's (also once the change log no longer holds the rows that name it)."""
    org, long = new_org(), "L" * 300
    await _tree(pg_provider, pg_db, org, extra=[{"_key": k, "recordName": k[:9], "connectorId": "app1", "orgId": org, "recordType": "FILE"} for k in (long, "z")],
                links=[edge("a", "records", long, "records", relationshipType="PARENT_CHILD"), edge(long, "records", "z", "records", relationshipType="PARENT_CHILD")])
    with ctx(org):
        await pg_provider.batch_create_edges([edge(long, "records", "g2", "recordGroups")], "belongsTo")
    await _types_all(org)
    await drainer.purge_quarantined(pg_db, org)      # the change log rows that name the long id cannot be projected; an operator drops them, and the connector is served again
    await flip(pg_db, org)
    tally.c.clear()
    walk, got = await _walk_and_kg(pg_provider, org)
    assert got == walk and long in got["below_f"] and "z" in got["below_f"] and long in got["group"]
    assert await _both(org, lambda: pg_provider.get_node_depths_batch("f", ["z"], 5, None)) == ({"z": 3}, {"z": 3})
    assert tally.c[("by_parent", "unheld")] and tally.c[("by_group_nest", "unheld")] and tally.c[("depths", "unheld")], dict(tally.c)


async def test_an_edge_left_after_its_record_was_removed_takes_the_walk(pg_provider, pg_db, tally) -> None:
    """a is removed and its edges stay: the walk still goes from f through a to b; kg holds no a (and b has no parent there), sees f's relation to a record it does not hold and
    hands the read to the walk."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    await _admin("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = 'a'", org)
    await flip(pg_db, org)
    tally.c.clear()
    walk, got = await _walk_and_kg(pg_provider, org)
    assert got == walk and "b" in got["below_f"] and got["depth_f"].get("b") == 2
    assert not _served(tally, "by_parent") and not _served(tally, "depths"), dict(tally.c)


async def test_a_group_kg_cannot_hold_takes_the_walk(pg_provider, pg_db, tally) -> None:
    """A record group whose id is longer than kg takes is not in kg, so its member m has no group there: the walk gives m level 1 under the App (a member of one of its live
    groups); kg sees m's belongs-to edge to a group it does not hold and hands the read to the walk."""
    org, long = new_org(), "G" * 300
    await _tree(pg_provider, pg_db, org, extra=[{"_key": "m", "recordName": "m", "connectorId": "app1", "orgId": org, "recordType": "FILE"}])
    with ctx(org):
        await pg_provider.batch_upsert_nodes([{"_key": long, "groupName": "long", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}],
                                             "recordGroups")
        await pg_provider.batch_create_edges([edge(long, "recordGroups", "app1", "apps"), edge("m", "records", long, "recordGroups")], "belongsTo")
    await drainer.purge_quarantined(pg_db, org)
    await flip(pg_db, org)
    tally.c.clear()
    walk, got = await _both(org, lambda: pg_provider.get_node_depths_batch("app1", ["m", "f"], 3, "app"))
    assert got == walk == {"m": 1, "f": 1}
    assert tally.c[("depths", "unheld")] and not _served(tally, "depths"), dict(tally.c)


async def test_an_asked_record_that_is_gone_while_its_edge_stays_takes_the_walk(pg_provider, pg_db, tally) -> None:
    """b is removed and the edge from a to it stays: the walk still gives b level 1 under a (it follows the edge, whatever is at its end); kg holds no b and hands the read to
    the walk."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    await _admin("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = 'b'", org)
    await flip(pg_db, org)
    tally.c.clear()
    walk, got = await _both(org, lambda: pg_provider.get_node_depths_batch("a", ["b"], 3, None))
    assert got == walk == {"b": 1}
    assert tally.c[("depths", "not_projected")] and not _served(tally, "depths"), dict(tally.c)

@pytest.mark.parametrize("what", ["by_parent", "depths", "depths_group", "depths_app", "by_group"])
async def test_a_sampled_read_that_differs_from_the_walk_takes_the_connector_back_to_the_walk(pg_provider, pg_db, monkeypatch, what) -> None:
    """The safety net: with every read sampled, a read kg answers is read again by kg and by the walk in one snapshot; a seeded difference in kg's structure (b moved under f in kg
    alone, and dropped from g2 there) demotes the connector, and the next read is the walk's."""
    from app.services.graph_db.postgres.kg import net
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    await _admin("""UPDATE kg.records SET parent_sk = (SELECT sk FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'f'), group_sk = NULL
        WHERE org_id = $1 AND coll = 3 AND id = 'b'""", org)
    monkeypatch.setenv(net.SAMPLE_ENV, "1")
    with ctx(org):
        if what == "by_parent":
            got = _ids(await pg_provider.get_records_by_parent_record("a", "app1", org, 1))
            assert got == ["a", "c"]                                       # kg answered, from the seeded structure
        elif what == "depths":
            assert "b" not in await pg_provider.get_node_depths_batch("a", ["b", "c"], 3, None)
        elif what == "depths_group":      # kg has b in no group below g1 and under f: one level less than the graph's
            assert (await pg_provider.get_node_depths_batch("g1", ["b"], 5, "recordGroup")) == {"b": 2}
        elif what == "depths_app":
            assert (await pg_provider.get_node_depths_batch("app1", ["b"], 5, "app")) == {"b": 2}
        else:
            assert "b" not in _ids(await pg_provider.get_records_by_record_group("g1", "app1", org, -1))
        await net.settle()
    async def state(tx) -> str:
        return await tx.fetchval("""SELECT s.mode FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk
            WHERE s.org_id = $1 AND k.coll = 1 AND k.id = 'app1'""", org)
    with ctx(org):
        mode = await pg_db.run(state)
        assert mode == "legacy"
        assert _ids(await pg_provider.get_records_by_parent_record("a", "app1", org, 1)) == ["a", "b", "c"]      # the walk's, from now on


# ---- plans -------------------------------------------------------------------------------------------------------------------------------------------------------------------------

N = 12_000


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_every_statement_is_answered_by_index_searches(pg_provider, pg_db) -> None:
    """EXPLAIN gate: on a connector of 12,000 records (a chain under f, a wide group), never analysed and then analysed, no statement scans a kg or graph table whole."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    await _admin("""INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, group_sk, path, leaf)
        SELECT $1, 70000000 + g, 3, 'plan-' || g, 3, a.app_sk, a.sk, g1.sk, a.path, true FROM generate_series(1, $2) g,
          (SELECT sk, app_sk, path FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'f') a, (SELECT sk FROM kg.records WHERE org_id = $1 AND coll = 2 AND id = 'g2') g1""", org, N)
    with ctx(org):
        row = await pg_db.run(lambda tx: tx.fetchrow("""SELECT (SELECT sk FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'a') AS a,
            (SELECT sk FROM kg.records WHERE org_id = $1 AND coll = 2 AND id = 'g1') AS g1, (SELECT app_sk FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'a') AS app""", org))
    cases = {
        "below": (kg_hier.BELOW, [row["a"], 100, row["app"], "app1", org, None, None, None, 0, None]),
        "nest": (kg_hier.NEST, ["g1", org, 100]),
        "group records": (kg_hier.GROUP_RECORDS, [[row["g1"]], "app1", org, None, None, None, row["app"], 0, 10]),
        "up": (kg_hier.UP, [["b", "c", "plan-7"], 9]),
        "group members": (kg_hier.GROUP_MEMBERS, [[row["a"]], row["g1"]]),
        "app members": (kg_hier.APP_MEMBERS, [[row["a"]], row["app"], "app1"]),
    }
    for state in ("fresh", "analysed"):
        if state == "analysed":
            await _admin("ANALYZE kg.records; ANALYZE kg.links; ANALYZE kg.node_keys; ANALYZE graph.nodes; ANALYZE graph.edges")
        for name, (sql, args) in cases.items():
            async def go(tx, sql=sql, args=args) -> list[str]:
                await tx.fetchval(kg_hier.PROFILE)
                ran = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, org, *args)
                return _scans((json.loads(ran) if isinstance(ran, str) else ran)[0]["Plan"])
            with ctx(org):
                bad = await pg_db.run(go, custom_plan=True)
            assert not bad, f"{state} {name}: {bad}"


async def test_the_levels_of_many_siblings_hold_each_ancestor_to_kg_once(pg_provider, pg_db) -> None:
    """1,000 asked siblings under a share a and f above them: the levels read gives a row per sibling and ancestor (3,000) and checks the edges of each node on the way
    up once (1,000 siblings, a, f), not once per row."""
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    await _admin("""INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, path, leaf)
        SELECT $1, 71000000 + g, 3, 'sib-' || g, 3, a.app_sk, a.sk, a.path || int8send(a.sk), true FROM generate_series(1, 1000) g,
          (SELECT sk, app_sk, path FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'a') a""", org)
    ids = [f"sib-{g}" for g in range(1, 1001)]

    async def go(tx) -> dict[str, Any]:
        await tx.fetchval(kg_hier.PROFILE)
        ran = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + kg_hier.UP, org, ids, 3)
        return (json.loads(ran) if isinstance(ran, str) else ran)[0]["Plan"]
    with ctx(org):
        plan = await pg_db.run(go, custom_plan=True)
    loops = [n.get("Actual Loops", 0) for n in _nodes(plan) if str(n.get("Relation Name", "")).startswith("edges")]
    assert plan["Actual Rows"] == 3000, plan["Actual Rows"]
    assert loops and max(loops) <= 1002, loops                                                  # one probe of each edge kind per node on the way up


def _nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [node, *(n for c in node.get("Plans", []) for n in _nodes(c))]

def _scans(node: dict[str, Any]) -> list[str]:
    """What in a plan reads a table by more than its key: a sequential scan, or an index (or bitmap index) scan whose condition bounds nothing but the
    organisation (and the collection)."""
    def keyed(cond: str) -> bool:
        return bool(re.search(r"\b(sk|id|parent_sk|group_sk|child_sk|from_id|to_id)\b|ROW\(", re.sub(r"(org_id|coll) = [^)]*", "", cond)))
    return [f"{n['Node Type']} on {n['Relation Name']}: {plan_gate.bounds(n) or 'no index condition'}" for n in plan_gate.scans(node, "")
            if not (b := plan_gate.bounds(n)) or not all(keyed(cond) for _, cond in b)]


async def test_a_cycle_check_whose_kg_read_times_out_is_answered_by_the_walk(pg_provider, pg_db, tally, monkeypatch) -> None:
    """A move's cycle guard (``is_record_descendant_of``) whose kg read runs past its limit still gets the walk's answer: its caller reads a failure as no cycle, so a
    timeout raised there would let a folder move into its own child. Only a read that asks for it (the trash listing) raises a timeout."""
    import app.core.db.uow as uow
    org = new_org()
    await _tree(pg_provider, pg_db, org)
    real = uow.Tx.fetchrow

    async def fetchrow(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if "pipeshub:kg.hier_pc_ancestor */" in sql:
            await self.fetchval("SELECT set_config('statement_timeout', '1ms', true)")
            await self.fetchval("SELECT pg_sleep(0.05)")
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetchrow", fetchrow)
    tally.c.clear()
    with _bound(org):
        assert await pg_provider.is_record_descendant_of("b", "f") is True             # f > a > b
    assert tally.c[("pc_ancestor", "error")] == 1 and not tally.c[("pc_ancestor", "kg")], dict(tally.c)
