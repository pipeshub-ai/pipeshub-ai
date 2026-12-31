"""The stored hierarchy depth of kg rows (kg_0035, ``kg.depth``): a recompute stores the depths the listing's walk counts (hierarchy links included), a depth-bounded
listing in the default order (updatedAt desc, kg_0036) reads by them only while they are ready and lists what the walk of each row lists, and a change of the hierarchy at any moment of a recompute (before its end,
during its walk, a crash, a stop) leaves the connector not ready, never ready with depths of another hierarchy."""
from __future__ import annotations

import asyncio
import os

import asyncpg
import pytest

from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import depth
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.kg.writers import KgWriter
from tests.support import plan_gate

from .pg_support import new_org
from .test_kg_derivation import ctx, edge
from .test_kg_first_drain import NO_STATS, RESTORE
from .test_kg_read import _admin, _bound, flip
from .test_kh_listing_flat import asks, prov, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
XS = [f"x{i:02d}" for i in range(30)]
EVERY = ["g1", "f1", "f2", "r1", "r2", "r3", "r4", "r9", *XS]
# The walk's depths: r4 has two hierarchy parents (f2 and g1), so one of them is a hierarchy link and its depth is the shorter way; r9 belongs to g1 without a
# hierarchy parent (depth 0, not reached: each row's way up decides it).
DEPTHS = {"g1": 1, "f1": 2, "r1": 2, "r4": 2, **dict.fromkeys(XS, 2), "f2": 3, "r2": 3, "r3": 4, "r9": 0}
# The order navigation lists in (the service's default), the one a depth-bounded listing reads by stored depth (kgl.DEPTH_SORTS); name ascending has no such index
# and walks each row.
DEFAULT = {"sort_field": "updatedAt", "sort_dir": "DESC"}
BY_NAME = {"sort_field": "name", "sort_dir": "ASC"}


async def _world(p, db, org: str) -> None:
    """app1 > g1 > f1 > f2 > r3; f1 > r2; g1 > r1, r4, x00..x29; f2 > r4 (a second hierarchy parent); r9 belongs to g1 only. app2 > g2. u1 may read everything."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("app1", "app2")], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": a, "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}
                                    for g, a in (("g1", "app1"), ("g2", "app2"))], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FOLDER" if k[0] == "f" else "FILE", "origin": "CONNECTOR"}
                                    for k in ("f1", "f2", "r1", "r2", "r3", "r4", "r9", *XS)]
                                   + [{"_key": "y1", "recordName": "y1", "connectorId": "app2", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        rel = [("app1", "apps", "g1", "recordGroups"), ("app2", "apps", "g2", "recordGroups"), ("g1", "recordGroups", "f1", "records"), ("g1", "recordGroups", "r1", "records"),
               ("g1", "recordGroups", "r4", "records"), ("f1", "records", "f2", "records"), ("f1", "records", "r2", "records"), ("f2", "records", "r3", "records"),
               ("f2", "records", "r4", "records"), ("g2", "recordGroups", "y1", "records"), *(("g1", "recordGroups", x, "records") for x in XS)]
        await p.batch_create_edges([edge(a, ac, b, bc, relationshipType="PARENT_CHILD") for a, ac, b, bc in rel], "nodeRelations")
        await p.batch_create_edges([edge("r9", "records", "g1", "recordGroups"), edge("g1", "recordGroups", "app1", "apps"), edge("g2", "recordGroups", "app2", "apps")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "recordGroups" if k[0] == "g" else "records", type="USER", role="READER") for k in EVERY], "permission")
    await flip(db, org)


async def _q(db, org: str, sql: str, *args):  # noqa: ANN202
    with _bound(org):
        return await db.run(lambda tx: tx.fetch(sql, org, *args))


async def _stored(db, org: str) -> dict:
    rows = await _q(db, org, "SELECT r.id, r.hdepth FROM kg.records r JOIN kg.node_keys a ON a.org_id = r.org_id AND a.sk = r.app_sk WHERE r.org_id = $1 AND a.id = 'app1'")
    return {r["id"]: r["hdepth"] for r in rows}


async def _ready(db, org: str) -> int | None:
    rows = await _q(db, org, "SELECT s.depth_ready FROM kg.projection_state s JOIN kg.node_keys a ON a.org_id = s.org_id AND a.sk = s.app_sk WHERE s.org_id = $1 AND a.id = 'app1'")
    return rows[0]["depth_ready"]


async def _recompute(db, org: str, **kw) -> str:
    with _bound(org):
        return await depth.recompute(db, org, "app1", **kw)


async def _change(p, db, org: str, *, add: list[tuple] = (), drop: list[tuple] = ()) -> None:
    """Hierarchy edges added or removed (parent, its collection, child) through the provider, and projected."""
    with ctx(org):
        for a, ac, b in drop:
            await p.delete_edge(a, ac, b, "records", "nodeRelations")
        if add:
            await p.batch_create_edges([edge(a, ac, b, "records", relationshipType="PARENT_CHILD") for a, ac, b in add], "nodeRelations")
    await drain_org(db, org)


def _scopes(monkeypatch) -> list[int]:
    """The depth bounds a listing read by stored depth."""
    used: list[int] = []
    real = kgl.depth_scopes

    def spy(n: int) -> list:
        used.append(n)
        return real(n)
    monkeypatch.setattr(kgl, "depth_scopes", spy)
    return used


async def _pages(p, org: str, d: int, granted: list[str] = EVERY, sort: dict = DEFAULT) -> tuple[list[str], int]:
    ids, _, first = await walk(p, org, 4, granted_ids=granted, max_depth=d, **sort)
    return ids, first["total"]


@pytest.mark.parametrize(("sort", "by_depth"), [(DEFAULT, [2, 3, 4]), (BY_NAME, [])], ids=["updated-desc", "name-asc"])
async def test_a_recompute_stores_the_walks_depths_and_a_bounded_listing_reads_by_them_listing_the_same(pg_db, monkeypatch, sort, by_depth) -> None:
    """The default order reads a bound too wide to carry by stored depth; name ascending, which no index of depth then order holds, walks each row. Both list what
    the walk lists."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    carried = {d: await _pages(p, org, d, sort=sort) for d in (0, 1, 2, 3, 4)}      # the rows within each bound, carried (WITHIN_MAX holds them all)
    assert await _ready(pg_db, org) is None
    assert await _recompute(pg_db, org) == "ready"
    assert await _ready(pg_db, org) > 0
    stored = await _stored(pg_db, org)
    assert {k: stored[k] for k in DEPTHS} == DEPTHS, stored
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)                      # each bound too wide to carry: the per-row walk, or the stored depths
    used = _scopes(monkeypatch)
    for d, want in carried.items():
        assert await _pages(p, org, d, sort=sort) == want, d
    assert sorted(set(used)) == by_depth, used                          # bounds 0 and 1 hold three rows or fewer: carried
    used.clear()
    await _admin_ready(org, None)
    for d, want in carried.items():
        assert await _pages(p, org, d, sort=sort) == want, d
    assert used == []                                                     # not ready: the per-row walk


async def _admin_ready(org: str, value: int | None) -> None:
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set")
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("UPDATE kg.projection_state SET depth_ready = $2 WHERE org_id = $1", org, value)
    finally:
        await con.close()


async def test_a_hierarchy_link_added_or_removed_clears_ready_and_the_next_recompute_has_its_depths(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    assert await _recompute(pg_db, org) == "ready"
    await _change(p, pg_db, org, add=[("g1", "recordGroups", "r3")])      # r3 gets a second parent: a hierarchy link two hops from the connector
    assert await _ready(pg_db, org) is None
    assert await _recompute(pg_db, org) == "ready"
    assert (await _stored(pg_db, org))["r3"] == 2
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    assert "r3" in (await _pages(p, org, 2))[0]
    await _change(p, pg_db, org, drop=[("g1", "recordGroups", "r3")])
    assert await _ready(pg_db, org) is None
    assert "r3" not in (await _pages(p, org, 2))[0]                       # not ready: the walk, which no longer finds the link
    assert await _recompute(pg_db, org) == "ready"
    assert (await _stored(pg_db, org))["r3"] == 4
    assert "r3" not in (await _pages(p, org, 2))[0]


async def test_a_move_during_a_recompute_leaves_the_connector_not_ready_until_it_runs_again(pg_db, monkeypatch) -> None:
    """r2 moves from f1 (depth 3) to g1 (depth 2) after the walk read the hierarchy and before its first write: the write finds its token cleared and the run ends
    ``changed``; nothing is ready, and the listing walks each row (r2 within two hops at once). The next run stores the new depth."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    real = depth._Run.write
    moved: list[bool] = []

    async def move_first(self, rows, *, renew=False) -> None:
        if rows and not moved:
            moved.append(True)
            await _change(p, pg_db, org, drop=[("f1", "records", "r2")], add=[("g1", "recordGroups", "r2")])
        await real(self, rows, renew=renew)
    monkeypatch.setattr(depth._Run, "write", move_first)
    assert await _recompute(pg_db, org) == "changed"
    assert await _ready(pg_db, org) is None
    assert "r2" in (await _pages(p, org, 2))[0]
    monkeypatch.setattr(depth._Run, "write", real)
    assert await _recompute(pg_db, org) == "ready"
    assert (await _stored(pg_db, org))["r2"] == 2
    assert "r2" in (await _pages(p, org, 2))[0]


async def _row(db, org: str, nid: str) -> list[tuple]:
    rows = await _q(db, org, "SELECT r.sk, r.coll, r.id, r.kind, r.hdepth, a.id AS app FROM kg.records r LEFT JOIN kg.node_keys a ON a.org_id = r.org_id AND a.sk = r.app_sk "
                    "WHERE r.org_id = $1 AND r.id = $2", nid)
    return [tuple(r) for r in rows]


async def test_a_childless_group_deleted_during_a_recompute_is_not_written_back(pg_db, monkeypatch) -> None:
    """g9, a group with no children, is deleted after the walk read it and before the first write. Nothing hung below it, so the token stands and the run ends ready;
    the write leaves g9 out."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "g9", "groupName": "g9", "connectorId": "app1", "orgId": org}], "recordGroups")
        await p.batch_create_edges([edge("app1", "apps", "g9", "recordGroups", relationshipType="PARENT_CHILD")], "nodeRelations")
    await drain_org(pg_db, org)
    assert len(await _row(pg_db, org, "g9")) == 1
    real = depth._Run.write
    asked: list[int] = []

    async def delete_first(self, rows, *, renew=False) -> None:
        if rows and not asked:
            asked.extend(r[2] == "g9" for r in rows)
            with ctx(org):
                await p.delete_nodes(["g9"], "recordGroups")
            await drain_org(pg_db, org)
            assert await _row(pg_db, org, "g9") == []
        await real(self, rows, renew=renew)
    monkeypatch.setattr(depth._Run, "write", delete_first)
    assert await _recompute(pg_db, org) == "ready"
    assert any(asked), "the run had no depth to write for the deleted group: the test proves nothing"
    assert await _row(pg_db, org, "g9") == []
    stored = await _stored(pg_db, org)
    assert {k: stored[k] for k in DEPTHS} == DEPTHS


async def test_a_row_that_moves_to_another_connector_during_a_recompute_gets_no_depth_of_the_old_one(pg_db, monkeypatch) -> None:
    """r1 moves from app1 to app2 after the walk of app1 read it and before the first write: app1's run does not end ready, and r1 has no depth from it."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    real = depth._Run.write
    moved: list[bool] = []

    async def move_first(self, rows, *, renew=False) -> None:
        if rows and not moved:
            moved.append(True)
            with ctx(org):
                await p.delete_edge("g1", "recordGroups", "r1", "records", "nodeRelations")
                await p.batch_update_nodes([{"id": "r1", "connectorId": "app2"}], "records")
            await drain_org(pg_db, org)
        await real(self, rows, renew=renew)
    monkeypatch.setattr(depth._Run, "write", move_first)
    assert await _recompute(pg_db, org) == "changed"
    assert moved
    assert await _ready(pg_db, org) is None
    [(*_, hdepth, app)] = await _row(pg_db, org, "r1")
    assert (hdepth, app) == (None, "app2")


async def test_a_run_writes_only_rows_its_own_connector_and_organisation_hold(pg_db) -> None:
    """Given a row of another connector, one of another organisation and one of its own, with its token standing, a run writes its own alone."""
    p, org, other = prov(pg_db), new_org(), new_org()
    await _world(p, pg_db, org)
    await _world(p, pg_db, other)
    [own], [foreign], [theirs] = await _row(pg_db, org, "r1"), await _row(pg_db, org, "y1"), await _row(pg_db, other, "r1")
    [app1] = await _row(pg_db, org, "app1")
    token = depth._pending()
    with _bound(org):
        assert await pg_db.run(lambda tx: KgWriter(tx).depth_pending(app1[0], token), write=True)
        await depth._Run(pg_db, org, "app1", app1[0], token).write([(*r[:4], 7) for r in (own, foreign, theirs)])
    assert await _row(pg_db, org, "r1") == [(*own[:4], 7, "app1")]
    assert await _row(pg_db, org, "y1") == [foreign]
    assert await _row(pg_db, other, "r1") == [theirs]


async def test_a_move_after_the_last_write_and_before_the_end_leaves_it_not_ready(pg_db, monkeypatch) -> None:
    """One write unit (every depth at once), then the move commits, then the end: it finds its pending token cleared and the connector stays not ready."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    real = depth._Run.write

    async def write_then_move(self, rows, *, renew=False) -> None:
        await real(self, rows, renew=renew)
        if rows:
            await _change(p, pg_db, org, drop=[("f1", "records", "r2")], add=[("g1", "recordGroups", "r2")])
    monkeypatch.setattr(depth._Run, "write", write_then_move)
    assert await _recompute(pg_db, org) == "changed"
    assert await _ready(pg_db, org) is None


async def test_a_crash_or_a_stop_in_the_middle_of_a_recompute_never_sets_ready(pg_db, monkeypatch) -> None:
    """Writes of three depths a unit: the second unit fails, and in another run the worker stops between two reads of the walk. Neither leaves the connector ready (a
    pending token stays, which a later run replaces once it is older than LEASE_S), the listing walks each row, and the next run makes it ready."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    monkeypatch.setattr(depth, "BATCH", 3)
    monkeypatch.setattr(depth, "PARENTS", 1)
    real = KgWriter.depth_set
    calls: list[int] = []

    async def crash_second(self, rows) -> int:
        calls.append(len(rows))
        if len(calls) == 2:
            raise RuntimeError("the process died")
        return await real(self, rows)
    monkeypatch.setattr(KgWriter, "depth_set", crash_second)
    with pytest.raises(RuntimeError):
        await _recompute(pg_db, org)
    assert (await _ready(pg_db, org)) < 0
    assert await _recompute(pg_db, org) == "busy"                       # the stopped run's token looks renewed until LEASE_S passes
    monkeypatch.setattr(depth, "LEASE_S", 0.0)
    monkeypatch.setattr(KgWriter, "depth_set", real)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    used = _scopes(monkeypatch)
    carried = (await _pages(p, org, 2))[0]
    assert used == []
    stop = asyncio.Event()
    real_run = pg_db.run
    reads: list[bool] = []

    async def stop_after_two(fn, **kw):  # noqa: ANN202
        reads.append(True)
        if len(reads) == 3:
            stop.set()
        return await real_run(fn, **kw)
    monkeypatch.setattr(pg_db, "run", stop_after_two)
    assert await _recompute(pg_db, org, stop=stop) == "stopped"
    monkeypatch.setattr(pg_db, "run", real_run)
    assert (await _ready(pg_db, org)) < 0
    assert await _recompute(pg_db, org) == "ready"
    assert (await _pages(p, org, 2))[0] == carried and used


async def test_a_walk_that_meets_another_connectors_row_leaves_the_connector_on_the_per_row_walk(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    await _change(p, pg_db, org, add=[("f1", "records", "y1")])          # app2's y1 under app1's f1
    assert await _recompute(pg_db, org) == "foreign"
    assert not (await _ready(pg_db, org) or 0) > 0
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    used = _scopes(monkeypatch)
    await _pages(p, org, 3)
    assert used == []


async def test_the_worker_recomputes_a_connector_that_has_not_been_ready_for_its_wait(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    state = depth.DueState()
    monkeypatch.setattr(depth, "QUIET_S", 3600.0)
    assert await depth.run_due(pg_db, org, state) == 0                   # seen not ready only now
    monkeypatch.setattr(depth, "QUIET_S", 0.0)
    assert await depth.run_due(pg_db, org, state) >= 1
    assert await _ready(pg_db, org) > 0
    assert await depth.run_due(pg_db, org, state) == 0                   # nothing due


async def test_a_sync_that_adds_and_renames_rows_keeps_the_connector_ready_with_the_walks_depths(pg_db, monkeypatch) -> None:
    """New records under f2 (three hops down) and under the connector's group, and a renamed record, written through the provider and projected: the connector stays
    ready, the new rows hold the depths the walk gives them, and a bounded page lists them as the walk of each row does."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    assert await _recompute(pg_db, org) == "ready"
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k in ("n1", "n2")]
                                   + [{"_key": "r1", "recordName": "r1 renamed", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("f2", "records", "n1", "records", relationshipType="PARENT_CHILD"),
                                    edge("g1", "recordGroups", "n2", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ("n1", "n2")], "permission")
    await drain_org(pg_db, org)
    assert await _ready(pg_db, org) > 0
    stored = await _stored(pg_db, org)
    assert (stored["n1"], stored["n2"]) == (4, 2), stored
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    used = _scopes(monkeypatch)
    granted = [*EVERY, "n1", "n2"]
    ids = (await _pages(p, org, 2, granted))[0]
    assert used and "n2" in ids and "n1" not in ids
    await _admin_ready(org, None)
    assert (await _pages(p, org, 2, granted))[0] == ids                            # the walk of each row lists the same


@pytest.mark.parametrize("sort", [DEFAULT, BY_NAME], ids=["updated-desc", "name-asc"])
async def test_a_bounded_listing_by_stored_depth_reads_no_row_deeper_than_its_bound(pg_db, monkeypatch, sort) -> None:
    """300 records under f2 (four hops down), newer than the rest: a page of the default order bounded at two hops reads the rows within two hops only, where the
    per-row walk reads them all in the order. Name ascending walks each row whether the connector is ready or not, and lists the same."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    deep = [f"z{i:03d}" for i in range(300)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k in deep], "records")
        await p.batch_create_edges([edge("f2", "records", k, "records", relationshipType="PARENT_CHILD") for k in deep], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in deep], "permission")
    await drain_org(pg_db, org)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    read: list[int] = []
    real = kh_listing.HeldProfile.fetch

    async def spy(self, sql, values) -> list:
        got = await real(self, sql, values)
        if "kg.listing_page" in sql:
            read.append(len(got))
        return got
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", spy)
    with ctx(org):
        walked = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=EVERY + deep), limit=50, max_depth=2, **sort)
    by_walk = sum(read)
    assert await _recompute(pg_db, org) == "ready"
    read.clear()
    with ctx(org):
        stored = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=EVERY + deep), limit=50, max_depth=2, **sort)
    assert [r["id"] for r in stored["rows"]] == [r["id"] for r in walked["rows"]] and stored["total"] == walked["total"]
    if sort is DEFAULT:
        assert sum(read) <= 36 < by_walk, (sum(read), by_walk)           # g1 and the 35 rows two hops down
    else:
        assert sum(read) == by_walk, (sum(read), by_walk)


async def test_a_prev_page_and_a_cursor_across_a_change_of_ready_list_what_the_walk_lists(pg_db, monkeypatch) -> None:
    """Pages of four in the default order bounded at two hops: a page read by stored depth and the next by the walk (ready cleared between them), or the other way
    round, resume at the same row; and a prev page from the second page's first row lists the first page."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    carried = (await _pages(p, org, 2))[0]
    assert await _recompute(pg_db, org) == "ready"
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    used = _scopes(monkeypatch)
    ready = await _ready(pg_db, org)

    async def page(after=None, direction="next") -> dict:
        with ctx(org):
            return await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=EVERY), limit=4, max_depth=2, after=after, direction=direction, **DEFAULT)

    def cursor(row: dict) -> dict:
        return {k: row[k] for k in ("nullRank", "sortKey", "id")}
    for flip_to in (None, ready):                  # ready, then not ready; then not ready, then ready again
        first = await page()
        await _admin_ready(org, flip_to)
        second = await page(cursor(first["rows"][-1]))
        assert [r["id"] for r in first["rows"] + second["rows"]] == carried[:8], flip_to
        back = await page(cursor(second["rows"][0]), "prev")
        assert [r["id"] for r in back["rows"]] == carried[:4], flip_to
    assert used


@pytest.mark.pg_table_lock           # changes the planner statistics of kg.records
async def test_the_default_order_bounded_by_depth_is_answered_by_index_searches_of_its_depth_index(pg_db, monkeypatch, kg_statistics_held) -> None:
    """EXPLAIN gate: 12,000 records four hops down (under f2), newer than every row within two hops. A page of the default order bounded at two hops, and the page back from its
    middle, its connector ready, never analysed and then analysed: every window reads records_depth_updated by one equality range per depth (no read of the connector's order),
    and reads no more rows than the bound holds plus one a range."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    await _admin("""INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, group_sk, path, leaf, updated_ms)
        SELECT $1, 72000000 + g, 3, 'deep-' || g, 3, f.app_sk, f.sk, f.group_sk, f.path || int8send(f.sk), true, 4000000000000 + g FROM generate_series(1, $2) g,
          (SELECT sk, app_sk, group_sk, path FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'f2') f""", org, 12_000)
    assert await _recompute(pg_db, org) == "ready"
    assert (await _stored(pg_db, org))["deep-1"] == 4
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    seen: list[tuple[str, tuple]] = []
    real = kh_listing.HeldProfile.fetch

    async def spy(self, sql, values) -> list:
        if "kg.listing_page" in sql:
            seen.append((sql, values))
        return await real(self, sql, values)
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", spy)
    # The state is set here: another test's ANALYZE leaves statistics that do not know this org, which is neither of the two.
    try:
        for state in ("fresh", "analysed"):
            await _admin("ANALYZE kg.records" if state == "analysed" else NO_STATS)
            seen.clear()
            with ctx(org):
                page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=EVERY), limit=50, max_depth=2, **DEFAULT)
                at = {k: page["rows"][20][k] for k in ("nullRank", "sortKey", "id")}
                back = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=EVERY), limit=50, max_depth=2, after=at, direction="prev", **DEFAULT)
            assert len(page["rows"]) == 35 and seen, (state, len(page["rows"]))       # every row within two hops: g1, f1, r1, r4, x00-x29 and r9 (depth 0)
            assert [r["id"] for r in back["rows"]] == [r["id"] for r in page["rows"][:20]], state
            for sql, values in seen:
                async def go(tx, sql=sql, values=values) -> list:
                    await tx.fetchrow(kgl.PAGE_PROFILE)
                    return plan_gate.scans(await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *values), "records")
                with ctx(org):
                    reads = [n for n in await pg_db.run(go, custom_plan=True) if any(i.endswith(("_list_updated_path", "_depth_updated", "_depth_name"))
                                                                                      for i, _ in plan_gate.bounds(n)) or n["Node Type"] == "Seq Scan"]
                bad = [f"{n['Node Type']}: {plan_gate.bounds(n)}" for n in reads if not plan_gate.keyed(n, r"\bhdepth = ", r".*records_depth_updated")]
                assert reads and not bad, f"{state}: {bad}"
                rows = sum(n["Actual Rows"] * n["Actual Loops"] for n in reads)
                assert rows <= 35 + len(reads), f"{state}: {rows} rows read by {len(reads)} ranges"
    finally:
        await _admin(RESTORE)


async def test_a_walk_in_pages_of_two_children_stores_the_same_depths(pg_db, monkeypatch) -> None:
    """One parent (g1) with 33 children read two at a time, one parent a read: the same depths as the walk in whole reads."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    monkeypatch.setattr(depth, "PAGE", 2)
    monkeypatch.setattr(depth, "PARENTS", 1)
    assert await _recompute(pg_db, org) == "ready"
    stored = await _stored(pg_db, org)
    assert {k: stored[k] for k in DEPTHS} == DEPTHS, stored


async def test_a_second_process_does_not_take_a_connector_whose_run_renewed_its_token(pg_db, monkeypatch) -> None:
    """A pending token renewed within LEASE_S is another process's run in flight: a recompute leaves it (``busy``). One older than LEASE_S is a run that stopped:
    a recompute takes the connector over and makes it ready."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    fresh = depth._pending()
    await _admin_ready(org, fresh)
    assert await _recompute(pg_db, org) == "busy"
    assert await _ready(pg_db, org) == fresh
    await _admin_ready(org, -((int(__import__("time").time() * 1000) - int(depth.LEASE_S * 1000) - 1000) * 1000))
    assert await _recompute(pg_db, org) == "ready"


async def test_rows_a_sync_adds_during_a_recompute_get_their_depths_at_its_end_and_a_moved_leaf_keeps_it_ready(pg_db, monkeypatch) -> None:
    """n1 (under f2) and n2 (under g1) arrive while the recompute runs, after its walk: the run ends ready and they hold the walk's depths. Then r3 moves from f2 to
    g1: a leaf, so the connector stays ready with r3 two hops down."""
    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    real = depth._Run.write
    added: list[bool] = []

    async def add_then_write(self, rows, *, renew=False) -> None:
        if rows and not added:
            added.append(True)
            with ctx(org):
                await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k in ("n1", "n2")],
                                           "records")
                await p.batch_create_edges([edge("f2", "records", "n1", "records", relationshipType="PARENT_CHILD"),
                                            edge("g1", "recordGroups", "n2", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
            await drain_org(pg_db, org)
        await real(self, rows, renew=renew)
    monkeypatch.setattr(depth._Run, "write", add_then_write)
    assert await _recompute(pg_db, org) == "ready"
    stored = await _stored(pg_db, org)
    assert (stored["n1"], stored["n2"]) == (4, 2), stored
    monkeypatch.setattr(depth._Run, "write", real)
    await _change(p, pg_db, org, drop=[("f2", "records", "r3")], add=[("g1", "recordGroups", "r3")])
    assert await _ready(pg_db, org) > 0
    assert (await _stored(pg_db, org))["r3"] == 2
