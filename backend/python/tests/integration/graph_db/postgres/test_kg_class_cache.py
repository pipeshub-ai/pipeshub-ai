"""A connector's classes are kept per kg epoch (``kg.read.connector_classes``): read once while nothing in kg changes, and read again after every write that can change what
they decide. After each write the sets ``class_sets`` gives from the kept index equal the ones a process with nothing kept reads, by id and by kg key."""
from __future__ import annotations

import os

import asyncpg
import pytest

from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org

from .pg_support import new_org, statements
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, _CommitsBeforeLiterals
from .test_kh_listing_flat import _tree, asks, prov, walk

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
