"""A connector's classes are kept per kg epoch (``kg.read.connector_classes``): read once while nothing in kg changes, and read again after every write that can change what
they decide. After each write the sets ``class_sets`` gives from the kept index equal the ones a process with nothing kept reads, by id and by kg key."""
from __future__ import annotations

import asyncio
import logging
import os
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org

from .pg_support import new_org, statements
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, _CommitsBeforeLiterals
from .test_kh_listing_flat import _seed_groups, _tree, asks, prov, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

# u1's grants in ``_tree``
GRANTED = {"g1", "f1", "f2", "r1", "r3", "r5", "r9"}
KEYS = "/* pipeshub:test.node_keys */ SELECT id, sk FROM kg.node_keys WHERE org_id = $1 AND coll <> 4 AND id = ANY($2::text[])"
APP_SK = "/* pipeshub:test.app_sk */ SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'"


async def _sets(db, org: str, granted: set[str]) -> dict[str, tuple | None]:
    """``class_sets`` of app1 for ``granted``, by id and by kg key, in one unit."""
    async def read(tx) -> dict[str, tuple | None]:
        app_sk = await tx.fetchval(APP_SK, org)
        sks = frozenset(r["sk"] for r in await tx.fetch(KEYS, org, sorted(granted)))
        out = {}
        for how, held in (("by_id", kh_listing.KhGrants(held=frozenset(granted))), ("by_sk", kh_listing.KhGrants(held=sks, by_sk=True))):
            got = await kh_listing.class_sets(tx, org, app_sk, held, app_id="app1")
            out[how] = None if got is None else (sorted(got["plain"]), sorted(got["own"]), sorted(got["unvouched"]))
        return out
    with ctx(org):
        return await db.run(read)


async def _fresh(db, org: str, granted: set[str], monkeypatch) -> dict[str, tuple | None]:
    """What a process with nothing kept answers."""
    with monkeypatch.context() as m:
        m.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        m.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
        return await _sets(db, org, granted)


async def _epoch(db, org: str) -> int:
    with ctx(org):
        return await db.run(lambda tx: tx.fetchval(kg_read.EPOCH, org))


async def test_two_listings_of_a_connector_at_one_epoch_read_its_classes_once(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    with statements(monkeypatch) as seen:
        first, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
        again, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
    assert first == again and first
    assert seen["kg.listing_classes"] == 1 and seen["kg.read_literals"] <= 1, dict(seen)


async def test_a_connector_over_the_class_bound_is_counted_once_per_epoch_and_lists_as_one_that_kept_nothing(pg_db, monkeypatch) -> None:
    """Every connector over CLASS_MAX (set to 0): its pages are decided window by window. The count that puts it over is read once while the epoch holds, again after a
    write, and the listing is the one a process with nothing kept gives."""
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    with monkeypatch.context() as m:
        m.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        expected, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
    with statements(monkeypatch) as seen:
        first, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
        again, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
    assert first == again == expected and first
    assert seen["kg.listing_classes"] == 1, dict(seen)
    granted = set(GRANTED)
    await _grant_added(p, org, granted)
    await drain_org(pg_db, org)
    with statements(monkeypatch) as seen:
        after, _, _ = await walk(p, org, 50, granted_ids=sorted(granted))
    assert seen["kg.listing_classes"] == 1, dict(seen)
    with monkeypatch.context() as m:
        m.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        assert after == (await walk(p, org, 50, granted_ids=sorted(granted)))[0]


async def _grant_added(p, org: str, granted: set[str]) -> None:
    with ctx(org):
        await p.batch_create_edges([edge("u1", "users", "r2", "records", type="USER", role="READER")], "permission")
    granted.add("r2")


async def _grant_removed(p, org: str, granted: set[str]) -> None:
    with ctx(org):
        await p.delete_edge("u1", "users", "f1", "records", "permission")
    granted.discard("f1")


async def _class_change(p, org: str, granted: set[str]) -> None:
    """A new folder with a record under it: classes kg did not hold, and the records stamped with them."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": t, "origin": "CONNECTOR"} for k, t in (("f3", "FOLDER"), ("r7", "FILE"))],
                                   "records")
        await p.batch_create_edges([edge("g1", "recordGroups", "f3", "records", relationshipType="PARENT_CHILD"), edge("f3", "records", "r7", "records", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", "f3", "records", type="USER", role="READER")], "permission")
    granted.add("f3")


async def _literal_deleted(p, org: str, granted: set[str]) -> None:
    with ctx(org):
        await p.batch_update_nodes([{"id": "f2", "isDeleted": True}], "records")      # a targeted update trashes: an upsert leaves trash state alone


async def _record_deleted(p, org: str, granted: set[str]) -> None:
    with ctx(org):
        await p.delete_nodes(["f2"], "records")


async def _record_moved(p, org: str, granted: set[str]) -> None:
    """r3 moves from f2 to g1: its chain, and so its class, changes."""
    with ctx(org):
        await p.delete_edge("f2", "records", "r3", "records", "nodeRelations")
        await p.batch_create_edges([edge("g1", "recordGroups", "r3", "records", relationshipType="PARENT_CHILD")], "nodeRelations")


async def _connector_deleted(p, org: str, granted: set[str]) -> None:
    with ctx(org):
        assert (await p.delete_connector_instance("app1", org))["success"] is True


# Every one of these writes kg.records or kg.links once projected (the epoch: kg_0034's write marks). A grant does too: the records it opens are restamped and their
# grant marks rewritten. The kept index holds nothing of a viewer either way: the viewer's grants are judged per request.
WRITES = {"grant_added": _grant_added, "grant_removed": _grant_removed, "class_change": _class_change, "literal_deleted": _literal_deleted, "record_deleted": _record_deleted,
          "record_moved": _record_moved, "connector_deleted": _connector_deleted}


@pytest.mark.parametrize("write", sorted(WRITES))
async def test_every_write_that_can_change_the_classes_reads_them_again_and_the_answer_is_a_fresh_one(pg_db, monkeypatch, write) -> None:
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    granted = set(GRANTED)
    with statements(monkeypatch) as seen:
        before = await _sets(pg_db, org, granted)
        assert await _sets(pg_db, org, granted) == before and seen["kg.listing_classes"] == 1      # kept: one read
    assert before["by_id"] is not None and before == await _fresh(pg_db, org, granted, monkeypatch)
    e0 = await _epoch(pg_db, org)
    await WRITES[write](p, org, granted)
    await drain_org(pg_db, org)                                                                        # the worker projects the write into kg
    assert await _epoch(pg_db, org) > e0
    with statements(monkeypatch) as seen:
        after = await _sets(pg_db, org, granted)
        assert await _sets(pg_db, org, granted) == after
    assert seen["kg.listing_classes"] == 1, dict(seen)                                                # read again once, then kept for the new epoch
    assert after == await _fresh(pg_db, org, granted, monkeypatch)


async def test_classes_read_after_a_write_the_unit_s_epoch_did_not_see_are_used_but_never_kept(pg_db) -> None:
    """Read committed: a write commits between the unit's epoch and its read of the classes. The classes answer this unit and are not kept under the older epoch."""
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    stale = "UPDATE kg.records SET leaf = leaf WHERE org_id = $1 AND id = $2"

    class _CommitsBeforeClasses(_CommitsBeforeLiterals):
        async def fetchrow(self, sql: str, *args: object) -> object:
            if sql == kg_read.CLASSES_AT:
                await _admin(self._write, *self._args)
            return await self._tx.fetchrow(sql, *args)

    async def read(tx) -> int:
        epoch = await tx.fetchval(kg_read.EPOCH, org)
        app_sk = await tx.fetchval(APP_SK, org)
        assert await kg_read.connector_classes(_CommitsBeforeClasses(tx, stale, org, "f1"), org, app_sk, kh_listing.CLASS_MAX) is not None
        return epoch, app_sk
    with ctx(org):
        epoch, app_sk = await pg_db.run(read)
    assert kg_read.CLASSES_KEPT.at((org, app_sk), epoch) is None and kg_read.CLASSES_KEPT.by_key == {}
    assert await _epoch(pg_db, org) > epoch
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(GRANTED)), limit=50)
    assert page["rows"] and kg_read.CLASSES_KEPT.by_key                                              # the next unit reads the new epoch and keeps it


async def _inheriting_tree(p, db, org: str) -> None:
    """``_tree`` where r2 inherits from f1, and u1 reads f1 both by its own grant and as a member of grp1."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "grp1", "name": "grp1", "orgId": org, "connectorId": "app1"}], "groups")
    await _tree(p, db, org)
    with ctx(org):
        await p.batch_create_edges([edge("r2", "records", "f1", "records")], "inheritPermissions")
        await p.batch_create_edges([edge("u1", "users", "grp1", "groups", type="USER", role="READER"),
                                    edge("grp1", "groups", "f1", "records", type="GROUP", role="READER")], "permission")
    await drain_org(db, org)


async def _viewer_sets(db, org: str) -> tuple[list[int], list[int], list[int]]:
    """``class_sets`` of app1 for u1's grants as kg holds them now (``VIEWER_GRANTS``, read per request), by kg key."""
    async def read(tx) -> tuple:
        app_sk = await tx.fetchval(APP_SK, org)
        rows = await tx.fetch(kh_listing.VIEWER_GRANTS, org, "u1", [app_sk], list(ORG_SHARE_PERMISSION_TYPES))
        held = kh_listing.KhGrants(held=frozenset(sk for r in rows for sk in r["sks"]), by_sk=True)
        got = await kh_listing.class_sets(tx, org, app_sk, held, app_id="app1")
        return sorted(got["plain"]), sorted(got["own"]), sorted(got["unvouched"])
    with ctx(org):
        return await db.run(read)


async def test_grants_and_memberships_are_read_per_request_and_never_move_the_epoch(pg_db, monkeypatch) -> None:
    """A grant or a group membership changes kg.scope_members or kg.principal_closure only, which no write mark counts: the epoch stays, the kept index stays (it holds nothing
    of a viewer), and the viewer's sets follow the change at once, as a process with nothing kept reads them."""
    p, org = prov(pg_db), new_org()
    await _inheriting_tree(p, pg_db, org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        sk = {r["id"]: r["sk"] for r in await con.fetch("SELECT id, sk FROM kg.node_keys WHERE org_id = $1", org)}
        r2_class = await con.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND id = 'r2'", org)
        grant = await con.fetchrow("SELECT * FROM kg.scope_members WHERE org_id = $1 AND principal_sk = $2 AND node_sk = $3", org, sk["u1"], sk["f1"])
        member = await con.fetchrow("SELECT * FROM kg.principal_closure WHERE org_id = $1 AND user_sk = $2 AND principal_sk = $3", org, sk["u1"], sk["grp1"])
        assert grant is not None and member is not None
        steps = [
            ("membership removed", "DELETE FROM kg.principal_closure WHERE org_id = $1 AND user_sk = $2 AND principal_sk = $3", (org, sk["u1"], sk["grp1"]), True),
            ("grant removed", "DELETE FROM kg.scope_members WHERE org_id = $1 AND principal_sk = $2 AND node_sk = $3", (org, sk["u1"], sk["f1"]), False),
            ("grant added", f"INSERT INTO kg.scope_members ({', '.join(grant.keys())}) VALUES ({', '.join(f'${i + 1}' for i in range(len(grant)))})", tuple(grant.values()), True),
            ("grant removed again", "DELETE FROM kg.scope_members WHERE org_id = $1 AND principal_sk = $2 AND node_sk = $3", (org, sk["u1"], sk["f1"]), False),
            ("membership added", f"INSERT INTO kg.principal_closure ({', '.join(member.keys())}) VALUES ({', '.join(f'${i + 1}' for i in range(len(member)))})", tuple(member.values()), True),
        ]
        with statements(monkeypatch) as seen:
            assert r2_class in (await _viewer_sets(pg_db, org))[0]                                       # r2 is opened by f1, which u1 holds twice
        assert seen["kg.listing_classes"] == 1
        for name, sql, args, opens in steps:
            e0 = await _epoch(pg_db, org)
            await con.execute(sql, *args)
            assert await _epoch(pg_db, org) == e0, name
            with statements(monkeypatch) as seen:
                got = await _viewer_sets(pg_db, org)
            assert seen["kg.listing_classes"] == 0, name                                                 # the kept index answers
            assert (r2_class in got[0]) is opens, name
            with monkeypatch.context() as m:
                m.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
                m.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
                assert got == await _viewer_sets(pg_db, org), name
    finally:
        await con.close()


async def test_a_connector_turned_off_and_on_moves_no_epoch_and_lists_as_before(pg_db, monkeypatch) -> None:
    """Whether kg serves a connector is read per request (``head``, before any class): off, the access check decides every row; on again, the kept classes answer."""
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    served, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
    e0 = await _epoch(pg_db, org)
    for mode in ("shadow", "enforce"):
        await _admin("UPDATE kg.projection_state SET mode = $2 WHERE org_id = $1 AND app_sk <> 0", org, mode)
        assert await _epoch(pg_db, org) == e0
        with statements(monkeypatch) as seen:
            again, _, _ = await walk(p, org, 50, granted_ids=sorted(GRANTED))
        assert again == served and seen["kg.listing_classes"] == 0, (mode, dict(seen))


async def _first_page(p, org: str, viewer: str) -> tuple[list[str], int]:
    """An unfiltered listing's first page for ``viewer`` (``VIEWERS``), in the service's order, and its total."""
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, grantee_ids=[viewer], granted_ids=VIEWERS[viewer]), limit=5, include_total=True,
                                                            sort_field="updatedAt", sort_dir="DESC")
    return [r["id"] for r in page["rows"]], page["total"]


async def _live(p, org: str, viewer: str, monkeypatch) -> tuple[list[str], int]:
    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")
        return await _first_page(p, org, viewer)


# Viewers of ``_seed_groups``' 40 groups and the groups each is granted: u1 every other one (the seed's), u2 every third, u3 one, u4 none.
VIEWERS = {"u1": [f"g{i:03d}" for i in range(0, 40, 2)], "u2": [f"g{i:03d}" for i in range(0, 40, 3)], "u3": ["g007"], "u4": []}


async def _seed_viewers(p, db, org: str) -> None:
    await _seed_groups(p, db, org, 40)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com"} for u in ("u2", "u3", "u4")], "users")
        await p.batch_create_edges([edge(u, "users", "app1", "apps") for u in ("u2", "u3", "u4")], "userAppRelation")
        await p.batch_create_edges([edge(u, "users", g, "recordGroups", type="USER", role="READER") for u in ("u2", "u3") for g in VIEWERS[u]], "permission")
    await drain_org(db, org)


async def test_first_pages_of_one_epoch_that_start_together_read_the_connector_s_classes_once(pg_db, monkeypatch) -> None:
    """Four first pages at once in a process with nothing kept, each for another viewer: one reads and builds the connector's index, the others wait for it and take it
    (at 10M records each built its own: four reads of 49,000 classes and four parses, 1.2-1.8 s each, in each process). Each viewer gets what the live walk gives it."""
    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    expected = [await _live(p, org, v, monkeypatch) for v in VIEWERS]
    assert [t for _, t in expected] == [40, 28, 2, 0]
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    real = kg_read.literals
    joined = asyncio.Event()
    waiters: list[int] = []

    class _Flights(dict):
        """``_BUILDING``, noting each look that finds a build in progress (the builder's own last look too)."""
        def get(self, key: object, default: object = None) -> object:
            got = super().get(key, default)
            if got is not None:
                waiters.append(1)
                if len(waiters) == len(VIEWERS) - 1:
                    joined.set()
            return got

    async def held(*a, **kw) -> dict:      # the build reads its literals only once every other page waits for it
        await asyncio.wait_for(joined.wait(), 30)
        return await real(*a, **kw)
    monkeypatch.setattr(kg_read, "_BUILDING", _Flights())
    monkeypatch.setattr(kg_read, "literals", held)
    with statements(monkeypatch) as seen:
        got = await asyncio.gather(*(_first_page(p, org, v) for v in VIEWERS))
    assert len(waiters) >= len(VIEWERS) - 1 and seen["kg.listing_classes"] == 1, (len(waiters), dict(seen))
    assert got == expected
    assert kg_read._BUILDING == {}


async def test_the_keepers_warm_up_leaves_a_first_page_no_class_or_literal_of_the_connector_to_read(pg_db, monkeypatch) -> None:
    """``kh_warm_classes`` (the plan keeper, at start and on each pass) builds the index of every connector kg serves at the epoch kg holds: the first page of an unfiltered
    listing in the process then reads no class and no literal (at 10M records 43,000 literals, seconds a page at 16 at once). After a write moves the epoch the next pass
    builds it again. Every viewer gets what the live walk gives it: the index holds nothing of a viewer."""
    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    for write in (False, True):
        if write:      # any write to kg.records moves the epoch: what was built for the one before serves no unit
            e0 = await _epoch(pg_db, org)
            await _admin("UPDATE kg.records SET leaf = leaf WHERE org_id = $1 AND id = 'g003'", org)
            assert await _epoch(pg_db, org) > e0
        with statements(monkeypatch) as seen, ctx(org):
            assert await p.kh_warm_classes() == 1
        assert seen["kg.listing_classes"] == 1 and seen["kg.read_literals"] >= 1, dict(seen)
        for v in VIEWERS:
            with statements(monkeypatch) as seen:
                got = await _first_page(p, org, v)
            assert seen["kg.listing_classes"] == 0 and seen["kg.read_literals"] == 0, (write, v, dict(seen))
            assert got == await _live(p, org, v, monkeypatch), (write, v)


async def test_the_warm_up_skips_a_connector_kg_does_not_serve_and_reads_nothing_with_kg_reads_off(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await _seed_groups(p, pg_db, org, 4)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")
        with statements(m) as seen, ctx(org):
            assert await p.kh_warm_classes() == 0
        assert not seen, dict(seen)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    with statements(monkeypatch) as seen, ctx(org):
        assert await p.kh_warm_classes() == 0
    assert seen["kg.listing_classes"] == 0 and kg_read.CLASSES_KEPT.by_key == {}, dict(seen)


async def test_a_warm_up_after_a_write_is_not_stopped_by_indexes_of_the_epoch_before(pg_db, monkeypatch) -> None:
    """The cache is full of this org's indexes of the epoch before a write: they serve no unit any more, so the next warm-up drops them and builds the new epoch's,
    instead of stopping as for a cache full of indexes pages use."""
    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    with ctx(org):
        assert await p.kh_warm_classes() == 1
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", kg_read.CLASSES_KEPT.used)      # full
    await _admin("UPDATE kg.records SET leaf = leaf WHERE org_id = $1 AND id = 'g003'", org)
    with statements(monkeypatch) as seen, ctx(org):
        assert await p.kh_warm_classes() == 1
    assert seen["kg.listing_classes"] == 1, dict(seen)
    with statements(monkeypatch) as seen:
        assert await _first_page(p, org, "u1") == await _live(p, org, "u1", monkeypatch)
    assert seen["kg.listing_classes"] == 0, dict(seen)


async def test_a_warm_up_never_evicts_an_index_of_this_epoch_and_a_page_still_does(pg_db, monkeypatch) -> None:
    """Two connectors' indexes of this epoch fill most of the cache, and app1's does not fit beside them. The warm-up builds app1's and keeps it only if it fits: evicting
    one a page uses would only make that page build it again. A page's own build still keeps its index, least recently used out."""
    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    with ctx(org):
        assert await p.kh_warm_classes() == 1
    size, epoch = kg_read.CLASSES_KEPT.used, await _epoch(pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    others = [(org, -1), (org, -2)]      # keys no connector has: indexes of other connectors, of this epoch
    for key in others:
        assert kg_read.CLASSES_KEPT.keep(key, epoch, kg_read.OverBound(n=10**6, clauses=100))
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 200 + size - 1)
    with ctx(org):
        await p.kh_warm_classes()
    assert all(kg_read.CLASSES_KEPT.at(key, epoch) is not None for key in others), kg_read.CLASSES_KEPT.by_key.keys()
    with statements(monkeypatch) as seen:
        assert await _first_page(p, org, "u1") == await _live(p, org, "u1", monkeypatch)
    assert seen["kg.listing_classes"] == 1, dict(seen)
    assert kg_read.CLASSES_KEPT.at(others[0], epoch) is None and len(kg_read.CLASSES_KEPT.by_key) == 2      # the page's build evicted the least recently used


async def test_a_page_that_waits_for_a_warm_up_keeps_the_index_the_warm_up_had_no_room_for(pg_db, monkeypatch) -> None:
    """The warm-up builds app1's index with no room left to keep it, and a page waits for that build: the page takes the index and keeps it as its own build would
    (least recently used out), so the page after it reads no class."""
    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    with ctx(org):
        assert await p.kh_warm_classes() == 1
    size, epoch = kg_read.CLASSES_KEPT.used, await _epoch(pg_db, org)
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
    for key in ((org, -1), (org, -2)):
        assert kg_read.CLASSES_KEPT.keep(key, epoch, kg_read.OverBound(n=10**6, clauses=100))
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 200 + size - 1)
    joined, registered = asyncio.Event(), asyncio.Event()
    real = kg_read.literals

    class _Flights(dict):
        def get(self, key: object, default: object = None) -> object:
            got = super().get(key, default)
            if got is not None:
                joined.set()
            return got

    async def held(*a, **kw) -> dict:      # the warm-up's read (it builds: its flight is registered) waits until the page waits for it
        registered.set()
        await asyncio.wait_for(joined.wait(), 30)
        return await real(*a, **kw)
    monkeypatch.setattr(kg_read, "_BUILDING", _Flights())
    monkeypatch.setattr(kg_read, "literals", held)

    async def warm() -> int:
        with ctx(org):
            return await p.kh_warm_classes()
    with statements(monkeypatch) as seen:
        warming = asyncio.ensure_future(warm())
        await asyncio.wait_for(registered.wait(), 30)      # the warm-up is the builder before the page starts
        got = await _first_page(p, org, "u1")
        await warming
    assert seen["kg.listing_classes"] == 1, dict(seen)
    monkeypatch.setattr(kg_read, "literals", real)
    assert got == await _live(p, org, "u1", monkeypatch)
    with statements(monkeypatch) as seen:
        assert await _first_page(p, org, "u1") == got
    assert seen["kg.listing_classes"] == 0, dict(seen)


async def test_a_process_warmed_before_serving_reads_no_class_or_literal_on_its_first_navigations(pg_db, monkeypatch) -> None:
    """A fresh process (nothing kept) that ran ``kh_warm_before_serving`` before taking requests: its first navigations of the connector, for four viewers at once and at
    depths 1 to 3, read no class and no literal, and list what the live walk lists. Without the warm-up the first of them read the connector's classes on its own path
    (at 10M records about 1 s each, in each fresh process)."""
    from app.agents.actions.knowledge_graph.navigator import GraphNavigator
    from app.containers.connector import kh_warm_before_serving

    p, org = prov(pg_db), new_org()
    await _seed_viewers(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com", "userId": f"m{u}", "isActive": True} for u in VIEWERS], "users")
    monkeypatch.setattr(p, "get_all_orgs", AsyncMock(return_value=[{"_key": org}]))

    async def navigations() -> list[list[str]]:
        async def one(u: str, depth: int) -> list[str]:
            with ctx(org):
                return sorted(r.id for r in (await GraphNavigator(p, f"m{u}", u, org).navigate(node_id="app1", depth=depth, page=1)).rows)
        return list(await asyncio.gather(*(one(u, d) for d in (1, 2, 3) for u in VIEWERS)))

    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")
        live = await navigations()
    assert any(live)
    for warm in (False, True):
        monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
        if warm:
            await kh_warm_before_serving(p, logging.getLogger("test"))
        with statements(monkeypatch) as seen:
            assert await navigations() == live
        assert seen["kg.listing_classes"] == (0 if warm else 1), (warm, dict(seen))
        if warm:
            assert seen["kg.read_literals"] == 0, dict(seen)
