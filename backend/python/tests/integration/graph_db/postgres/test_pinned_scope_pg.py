"""A search pinned to given virtual record ids reads access only for those ids, and answers exactly the whole scope cut to them, on PostgreSQL.

Two kinds of world. Random ones (``test_accessible_scope_differential.build`` and ``extras``): an app that opens everything, record-level
connectors with access rules, inheritance, two parents, chains past the walk's depth, grants to a user, a group and the organization,
collections, deleted, internal, placeholder, unindexed and indexed-copy records, records that share a virtual record id, source dates; read
with the graph's walk and with every connector served from kg. And the permission conformance corpus (``tests/permissions``), with a source
creation time on each record. For each viewer, with no filter, a source window, one connector at a time and an excluded connector: random
subsets of the virtual record ids, with one no record carries, read pinned must equal the unpinned read cut to them (``pinned_scope``).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
(Neo4j and ArangoDB: ``tests/permissions/test_pinned_scope.py``.)
"""
from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest

import app.services.graph_db.postgres.access as access_module
from app.core.org_context import OrgContext, bind
from tests.permissions.graph import Namespace
from tests.permissions.pinned_scope import WINDOW, dated, pinned_findings
from tests.permissions.scenario import load_all

from .test_access import w as w
from .test_accessible_scope_differential import KB, LVL, WIDE, build, extras
from .test_conformance import PgLayer, _hex
from .test_kg_read import flip

if TYPE_CHECKING:
    from .test_access import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

USERS = ("uid-u1", "uid-u2", "uid-u3", "uid-nobody")
VARIANTS = [{}, {"time_range": {"source_created_after_ms": 40, "source_created_before_ms": 70}}, {"exclude_app_ids": frozenset({LVL})},
            *({"filters": {"apps": [a]}} for a in (WIDE, LVL, KB))]


@pytest.mark.parametrize("promote", [False, True], ids=["walk", "kg"])
@pytest.mark.parametrize("seed", range(4))
async def test_a_pinned_read_of_a_random_world_is_the_whole_scope_cut_to_the_pinned_ids(w: World, pg_db, seed: int, promote: bool) -> None:
    rng = random.Random(seed)
    recs = await build(w, rng, w.org, n=40)
    await extras(w, rng, recs)
    if promote:
        assert (await flip(pg_db, w.org))[0], "the world was not promoted: the test proves nothing"
    universe = sorted({d["virtualRecordId"] for d in recs.values()})
    found: list[str] = []
    for uid in USERS:
        async def read(uid: str = uid, **kw: object) -> dict[str, str]:
            return await w.p.get_accessible_virtual_record_ids(uid, w.org, raise_on_error=True, **kw)
        found += await pinned_findings(read, universe, VARIANTS, random.Random(f"{seed}-{uid}"), label=uid)
    assert not found, "\n".join(found[:40])


async def test_a_pinned_read_reads_only_the_records_of_its_ids(w: World, pg_db) -> None:
    """No walk of the graph runs for a pinned read: its candidates are the records of its ids, found by the vetted read."""
    recs = await build(w, random.Random(7), w.org, n=40)
    walked: list[str] = []
    real = access_module.reachable_records
    by_vrid = access_module.record_ids_by_virtual_id
    vetted: list[object] = []

    async def spy(*a: object, **kw: object) -> tuple:
        walked.append("walk")
        return await real(*a, **kw)

    async def vetted_spy(*a: object, **kw: object) -> list[str] | None:
        vetted.append(found := await by_vrid(*a, **kw))
        return found
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(access_module, "reachable_records", spy)
        mp.setattr(access_module, "record_ids_by_virtual_id", vetted_spy)
        vrids = sorted({d["virtualRecordId"] for d in recs.values() if d["connectorId"] == LVL})[:3]
        await w.p.get_accessible_virtual_record_ids("uid-u1", w.org, raise_on_error=True, virtual_record_ids=vrids)
        assert walked == []
        assert vetted and vetted[0], vetted      # the records were found by the vetted read, not by a read of the key
        await w.p.get_accessible_virtual_record_ids("uid-u1", w.org, raise_on_error=True)
        assert walked, "the unpinned read never walked: the spy proves nothing"


async def test_a_pinned_read_of_the_permission_corpus_is_the_whole_scope_cut_to_the_pinned_ids(pg_provider, pg_db) -> None:
    layer = PgLayer(pg_provider, pg_db)
    shape = layer.shape
    layer.shape = lambda graph: dated(shape(graph))  # type: ignore[method-assign]
    scenarios = load_all()
    worlds = [s.final_world() for s in scenarios]
    found: list[str] = []
    try:
        await layer.preload(worlds)
        for i, (s, world) in enumerate(zip(scenarios, worlds, strict=True)):
            ns = Namespace(layer._prefix[world])
            org = _hex(ns.org)
            universe = sorted({ns.id(n.vrid or f"v-{n.id}") for n in world.nodes if n.kind == "record"})
            apps = [ns.id(n.id) for n in world.nodes if n.kind == "app"]
            variants = [{}, {"time_range": WINDOW}, *({"filters": {"apps": [a]}} for a in apps[:2]),
                        *([{"exclude_app_ids": frozenset(apps[:1])}] if apps else [])]
            rng = random.Random(i)
            with bind(OrgContext(org, None, "job", "job:test", "t")):
                for viewer in world.users():
                    async def read(viewer: str = viewer, ns: Namespace = ns, org: str = org, **kw: object) -> dict[str, str]:
                        return await pg_provider.get_accessible_virtual_record_ids(ns.id(viewer), org, raise_on_error=True, **kw)
                    found += await pinned_findings(read, universe, variants, rng, label=f"{s.id} {viewer}", unknown=ns.id("no-such-vrid"))
    finally:
        await layer.release(worlds)
    assert not found, "\n".join(found[:40])


async def test_two_copies_of_one_virtual_record_cite_the_same_record_whatever_the_collation(w: World, pg_db) -> None:
    """``Bcopy`` sorts before ``acopy`` by code point and after it under most collations: the pinned read cites the record the
    unpinned one does, for many virtual record ids (more than the vetted read takes in one call) and for one."""
    await w.nodes("users", {"_key": "uc", "userId": "uid-uc"})
    await w.nodes("apps", {"_key": "open", "type": "CONNECTOR", "permissionModel": "APP_LEVEL"})
    await w.edge("permission", ("users", "uc"), ("apps", "open"), type="USER", role="READER")
    docs = [{"_key": rid, "connectorId": "open", "recordName": rid, "virtualRecordId": "v-same", "indexingStatus": "COMPLETED",
             "origin": "CONNECTOR", "recordType": "FILE", "isDeleted": False} for rid in ("Bcopy", "acopy")]
    await w.nodes("records", *docs)
    for d in docs:
        await w.edge("belongsTo", ("records", d["_key"]), ("apps", "open"))
    collated = await pg_db.run(lambda tx: tx.fetchval("SELECT 'Bcopy' < 'acopy'"))
    whole = await w.p.get_accessible_virtual_record_ids("uid-uc", w.org, raise_on_error=True)
    assert whole == {"v-same": "Bcopy"}, (whole, collated)
    for pin in (["v-same"], ["v-same", *(f"v-none-{i}" for i in range(1500))]):
        assert await w.p.get_accessible_virtual_record_ids("uid-uc", w.org, raise_on_error=True, virtual_record_ids=pin) == whole
