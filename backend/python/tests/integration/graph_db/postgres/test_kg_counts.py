"""The counters of the typed graph (kg.counts): after any sequence of changes, folded or not, a key's rows sum to count(*) of what it counts (by the listing's own
predicates); a seed counts a connector whole and repairs what drifted; a fold that races the writers loses and doubles nothing; and a listing that counts from them
counts only what the viewer's classes open; the check reports counters that differ from a recount and repairs nothing."""
from __future__ import annotations

import asyncio
import logging
import os
import random

import asyncpg
import pytest

from app.plugins.telemetry.modules import kg_metrics
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import counts
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.writers import KgWriter

from .pg_support import exact_totals, new_org
from .test_kg_derivation import ctx, edge, prov
from .test_kg_projection import run, update_node
from .test_kg_projection_races import OPS, everything2, world2
from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

TRUTH = f"""SELECT r.app_sk, 1::smallint AS facet, r.class_id, r.kind, r.folder, NULL::text AS record_type, NULL::text AS origin, count(*) AS n FROM kg.records r
    WHERE r.org_id = $1 AND r.app_sk IS NOT NULL AND {kgl.LIVE} AND {kgl.DECIDED} GROUP BY 1, 3, 4, 5"""
HELD = """SELECT app_sk, facet, class_id, kind, folder, record_type, origin, sum(n) AS n FROM kg.counts WHERE org_id = $1 AND facet <> 0
    GROUP BY 1, 2, 3, 4, 5, 6, 7 HAVING sum(n) <> 0"""


def _keyed(rows) -> dict:
    return {tuple(r[c] for c in counts.KEY): r["n"] for r in rows}


async def state(p, org: str) -> tuple[dict, dict, int]:
    """(count(*) by key, the counters by key, the deltas not folded), read when no write is running. The write marks (app_sk 0, kg_0034) are no counter."""
    async def go(tx) -> tuple:
        return _keyed(await tx.fetch(TRUTH, org)), _keyed(await tx.fetch(HELD, org)), await tx.fetchval("SELECT count(*) FROM kg.counts WHERE org_id = $1 AND app_sk <> 0 AND NOT folded", org)
    with ctx(org):
        return await p._q(go, None)


async def fence_some(p, org: str, rng: random.Random, *, lift: bool) -> None:
    """Hide (or show again) a random record of the org as a pending restamp does: the rows leave (or rejoin) what a listing counts by class."""
    async def go(tx) -> None:
        rows = await tx.fetch("SELECT sk, coll, id, kind FROM kg.records WHERE org_id = $1 AND kind IN (2, 3) ORDER BY sk", org)
        if rows:
            pick = rng.sample(list(rows), k=min(len(rows), rng.randint(1, 3)))
            await KgWriter(tx).fence_rows([(r["sk"], r["coll"], r["id"], r["kind"]) for r in pick], None if lift else 77)
    with ctx(org):
        await p._q(go, None, write=True)


async def fold_all(pg_db, org: str) -> None:
    with ctx(org):
        while await counts.fold(pg_db, org):
            pass


@pytest.mark.parametrize("seed", range(40))
async def test_after_random_changes_the_counters_are_count_star_folded_or_not(pg_db, seed: int) -> None:
    rng = random.Random(seed)
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))
    for _ in range(rng.randint(3, 10)):
        r = rng.random()
        if r < 0.15:
            await fence_some(p, org, rng, lift=False)
        elif r < 0.25:
            await fence_some(p, org, rng, lift=True)
        elif r < 0.4:
            await fold_all(pg_db, org)
        else:
            await run(p, org, await rng.choice(OPS)(p, org))
        truth, held, _ = await state(p, org)
        assert held == truth
    await fold_all(pg_db, org)
    truth, held, unfolded = await state(p, org)
    assert held == truth and unfolded == 0


async def test_a_seed_counts_a_connector_whole_repairs_a_drift_and_marks_it_readable(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))

    async def app_sk(tx) -> int:
        return await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
    with ctx(org):
        sk = await p._q(app_sk, None)
        assert await p._q(lambda tx: counts.class_rows(tx, org, sk, [1]), None) is None          # not counted whole yet: not read

        async def drift(tx) -> None:
            await KgWriter(tx).counts_add([(sk, 2, None, None, None, "FILE", "CONNECTOR", 1000)])
        await p._q(drift, None, write=True)
    truth, held, _ = await state(p, org)
    assert held != truth
    with ctx(org):
        assert await counts.seed(pg_db, org, sk)
    truth, held, _ = await state(p, org)
    assert held == truth
    with ctx(org):
        assert await p._q(lambda tx: counts.class_rows(tx, org, sk, []), None) == {}


async def test_the_check_reports_the_keys_whose_counters_differ_from_a_recount_and_changes_nothing(pg_db, caplog, monkeypatch) -> None:
    results: list[str] = []
    monkeypatch.setattr(kg_metrics.COUNTS_CHECKED, "inc", lambda *labels, value=1.0: results.extend(labels))
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))
    assert await counts.check(pg_db, org, "app1") == []                              # not counted whole yet: nothing to compare, nothing reported
    assert results == ["unseeded"]                                                   # and not counted as a check that found the counters right
    await counts.run(pg_db, org)
    assert await counts.check(pg_db, org, "app1") == []                              # counted whole: the counters are the recount
    assert results == ["unseeded", "same"]

    async def first_key(tx) -> asyncpg.Record:
        return await tx.fetchrow("""SELECT c.app_sk, c.class_id, c.kind, c.folder, sum(c.n)::bigint AS n FROM kg.counts c JOIN kg.node_keys k ON k.org_id = c.org_id AND k.sk = c.app_sk
            WHERE c.org_id = $1 AND k.coll = 1 AND k.id = 'app1' AND c.facet = 1 GROUP BY 1, 2, 3, 4 ORDER BY 2, 3, 4 LIMIT 1""", org)
    with ctx(org):
        key = await p._q(first_key, None)
        assert key is not None

        async def drift(tx) -> None:
            await KgWriter(tx).counts_add([(key["app_sk"], 1, key["class_id"], key["kind"], key["folder"], None, None, 5)])
        await p._q(drift, None, write=True)
    before = await state(p, org)
    with caplog.at_level(logging.ERROR, logger=counts.logger.name):
        found = await counts.check(pg_db, org, "app1")
    assert found == [{"class_id": key["class_id"], "kind": key["kind"], "folder": key["folder"], "kept": key["n"] + 5, "counted": key["n"]}]
    assert await state(p, org) == before                                             # reported, not repaired
    assert any("kg counters of connector app1" in r.getMessage() for r in caplog.records)
    assert results == ["unseeded", "same", "differs"]
    assert await counts.check(pg_db, org, "app2") == []                              # another connector of the org is not named
    assert await counts.check(pg_db, new_org(), "app1") == []                        # nor is a connector of another org


async def test_a_fold_that_races_the_writers_loses_and_doubles_nothing(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))
    rng = random.Random(7)
    done = asyncio.Event()

    async def writer() -> None:
        try:
            for _ in range(20):
                await run(p, org, await rng.choice(OPS)(p, org))
        finally:
            done.set()

    async def folder() -> None:
        while not done.is_set():
            with ctx(org):
                await counts.fold(pg_db, org, limit=3)
            await asyncio.sleep(0)
    await asyncio.gather(writer(), folder(), folder())
    truth, held, _ = await state(p, org)
    assert held == truth


async def test_the_counters_of_one_organisation_are_never_read_or_folded_by_another(pg_db) -> None:
    p, a, b = prov(pg_db), new_org(), new_org()
    for o in (a, b):
        await world2(p, o)
        await run(p, o, await everything2(p, o))
    before = await state(p, b)
    await fold_all(pg_db, a)
    assert await state(p, b) == before and before[2] > 0                                         # b's deltas are still there, unfolded
    with ctx(a):
        assert await p._q(lambda tx: tx.fetchval("SELECT count(*) FROM kg.counts WHERE org_id = $1", b), None) == 0       # the row policy hides them


async def test_the_write_marks_move_the_epoch_with_every_write_keep_it_through_the_fold_and_change_no_count(pg_db) -> None:
    """kg_0034: the rows under app_sk 0 and facet 0 are write marks, not counts. Every write to kg.records or kg.links moves the org's epoch (their sum), a change that writes
    neither (of a user's groups) leaves it, the fold keeps it, and no count, seed or check of any connector reads them: each connector's counters are still its rows, by the listing's read and by the check."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))
    await counts.run(pg_db, org)

    async def look(tx) -> tuple:
        apps = [r["sk"] for r in await tx.fetch("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 ORDER BY sk", org)]
        classes = [r["id"] for r in await tx.fetch("SELECT id FROM kg.scope_classes WHERE org_id = $1", org)]
        listed = {a: await counts.class_rows(tx, org, a, classes) for a in apps}
        recount = {a: {(r["kind"], r["folder"]): r["n"] for r in await tx.fetch(f"SELECT kind, folder, count(*) AS n FROM kg.records r WHERE org_id = $1 AND app_sk = $2 AND {kgl.LIVE} AND {kgl.DECIDED} GROUP BY 1, 2", org, a)} for a in apps}
        unseeded = [r["app_sk"] for r in await tx.fetch(counts.UNSEEDED, org, 100)]
        return await tx.fetchval(kg_read.EPOCH, org), apps, listed, recount, unseeded
    with ctx(org):
        epoch, apps, listed, recount, unseeded = await p._q(look, None)
    assert epoch > 0 and 0 not in apps and unseeded == []
    assert listed == recount and any(listed.values())
    rng = random.Random(3)
    written = 0
    for _ in range(4):
        st = await run(p, org, await rng.choice(OPS)(p, org))
        writes = bool(st.records or st.records_deleted or st.links)
        written += writes
        with ctx(org):
            moved, apps, listed, recount, unseeded = await p._q(look, None)
        assert (moved > epoch if writes else moved == epoch) and listed == recount and unseeded == []
        await fold_all(pg_db, org)
        with ctx(org):
            folded, apps, listed, recount, unseeded = await p._q(look, None)
            marks = await p._q(lambda tx: tx.fetch("SELECT folded, n FROM kg.counts WHERE org_id = $1 AND app_sk = 0", org), None)
        assert folded == moved and listed == recount and [tuple(m) for m in marks] == [(True, moved)]
        epoch = moved
    assert written
    for app in ("app1", "app2"):
        assert await counts.check(pg_db, org, app) == []


async def _group_world(p, db, org: str, n: int) -> None:
    """One connector of ``n`` records under a group that ``u1`` is granted on (every record inherits it); ``u2`` may use the connector and is granted nothing."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "recordName": f"R{i:04d}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
                                    for i in range(n)], "records")
        await p.batch_create_edges([edge(f"r{i:04d}", "records", "g1", "recordGroups") for i in range(n)], "belongsTo")
        await p.batch_create_edges([edge("g1", "recordGroups", f"r{i:04d}", "records", relationshipType="PARENT_CHILD") for i in range(n)], "nodeRelations")
        await p.batch_create_edges([edge(f"r{i:04d}", "records", "g1", "recordGroups") for i in range(n)], "inheritPermissions")
        await p.batch_upsert_nodes([{"_key": "u1", "userId": "user-1", "orgId": org, "email": "u@example.com"}, {"_key": "u2", "userId": "user-2", "orgId": org, "email": "v@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps"), edge("u2", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", "g1", "recordGroups", type="USER", role="READER")], "permission")
    await flip(db, org)


def _asks(org: str, user: str, **kw) -> dict:
    return {"app_id": "app1", "org_id": org, "grantee_ids": [user], "gated_app_ids": ["app1"], "granted_ids": kw.pop("granted_ids", ["g1"] if user == "u1" else []), **kw}


async def _page(p, org: str, user: str, **kw) -> dict:
    with ctx(org):
        return await p.get_knowledge_hub_connector_page_v3(**_asks(org, user, **kw), limit=3, include_total=True)


async def test_a_listing_counts_past_its_cap_from_the_counters_and_only_what_the_viewer_may_read(pg_db, monkeypatch) -> None:
    exact_totals(monkeypatch, on=False)                          # what is not counted by the counters stops at the cap
    p, org = prov(pg_db), new_org()
    await _group_world(p, pg_db, org, 12)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 4)
    monkeypatch.delenv("PG_KG_COUNTERS", raising=False)                          # the default: read
    page = await _page(p, org, "u1")
    assert page["total"] == 4 and page["totalCapped"] is True                    # not counted whole yet: counted where the rows are, up to the cap
    await counts.run(pg_db, org)
    monkeypatch.setenv("PG_KG_COUNTERS", "0")
    page = await _page(p, org, "u1")
    assert page["total"] == 4 and page["totalCapped"] is True                    # the switch off: the same
    monkeypatch.delenv("PG_KG_COUNTERS")
    page = await _page(p, org, "u1")
    assert page["total"] == 13 and not page.get("totalCapped") and page["counts"] == {"record": 12, "recordGroup": 1}       # the group itself: by its own grant, counted where it is
    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")                                               # the walk decides every row, and counts them all (COUNT_SCAN): the same total and counts
        walk = await _page(p, org, "u1")
    assert (walk["total"], walk["counts"], walk.get("totalCapped")) == (page["total"], page["counts"], page.get("totalCapped"))
    with ctx(org):                                                                # and the listing lists exactly that many rows
        whole = await p.get_knowledge_hub_connector_page_v3(**_asks(org, "u1"), limit=100, include_total=False)
    assert len({r["id"] for r in whole["rows"]}) == len(whole["rows"]) == page["total"]
    nobody = await _page(p, org, "u2")                                            # granted nothing: the counters say nothing of the rows
    assert nobody["total"] == 0 and not nobody["rows"]
    filtered = await _page(p, org, "u1", filters={"search_query": "R000"})        # a filter is counted where the rows are
    assert filtered["total"] == 4 and filtered["totalCapped"] is True


async def _hider(p, db, org: str, filled: bool) -> None:
    """A group of the connector that hides its children, which ``u1`` is granted nothing on. ``filled``: it holds ``hx``, a record ``u1`` cannot read, and ``hr``, one ``u1`` could
    read by the grant it inherits from ``g1`` (the counters count it with the rest of its class) but that the group hides."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "hid", "groupName": "Hider", "connectorId": "app1", "orgId": org, "hideChildren": True}], "recordGroups")
        if filled:
            await p.batch_upsert_nodes([{"_key": k, "recordName": k.upper(), "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k in ("hx", "hr")], "records")
            await p.batch_create_edges([edge(k, "records", "hid", "recordGroups") for k in ("hx", "hr")], "belongsTo")
            await p.batch_create_edges([edge("hid", "recordGroups", k, "records", relationshipType="PARENT_CHILD") for k in ("hx", "hr")], "nodeRelations")
            await p.batch_create_edges([edge("hr", "records", "g1", "recordGroups")], "inheritPermissions")
    await flip(db, org)


SCENARIOS = {
    "type": {"filters": {"node_types": ["record"]}}, "date": {"filters": {"updated_at": {"lte": 2**40}}}, "search": {"filters": {"search_query": "R000"}},
    "start": {"start_id": "g1", "start_type": "recordGroup"}, "start_page_2": {"start_id": "g1", "start_type": "recordGroup", "page": 2},
}      # not the unfiltered first page and page 2: their total still says whether a hiding group has a row


async def _scenario_page(p, org: str, name: str) -> dict:
    kw = dict(SCENARIOS[name])
    if kw.pop("page", None) == 2:      # the page after the first one's last row
        first = await _page(p, org, "u1", **kw)
        kw["after"] = {k: first["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
    return await _page(p, org, "u1", **kw)


@pytest.mark.parametrize("cap", [True, False], ids=["capped", "exact"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_a_total_does_not_say_whether_a_group_the_viewer_cannot_read_hides_something(pg_db, monkeypatch, scenario: str, cap: bool) -> None:
    """Two connectors alike for ``u1`` (12 records and the group it reads, more than the cap): in one an unreadable group that hides its children is empty, in the other it holds a
    record ``u1`` cannot read and one it could, which the group hides. The total, its counts and whether it is capped are the same in both, for each filtered or scoped request (the unfiltered total is a follow-up). A flatten
    below a start is counted by its own rows, never from the connector's counters (the group's 12 records, never the connector's 13): all of them by a page whose windows met them
    all, else a lower bound past the cap."""
    exact_totals(monkeypatch, on=not cap)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 4)
    monkeypatch.delenv("PG_KG_COUNTERS", raising=False)
    answers = []
    for filled in (False, True):
        p, org = prov(pg_db), new_org()
        await _group_world(p, pg_db, org, 12)
        await _hider(p, pg_db, org, filled)
        await counts.run(pg_db, org)
        page = await _scenario_page(p, org, scenario)
        answers.append((page["total"], page["counts"], bool(page.get("totalCapped"))))
    assert answers[0] == answers[1], answers
    if scenario.startswith("start"):
        assert answers[0][0] <= 12 and answers[0][2] is (answers[0][0] < 12), answers


async def _own_records(p, org: str, n: int) -> list[str]:
    """``n`` records of the connector outside the group, each granted to ``u1`` alone: their rows need their own grant, so the scan counts them, never the counters."""
    ids = [f"o{i:04d}" for i in range(n)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": i, "recordName": i.upper(), "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for i in ids], "records")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ids], "permission")
    return ids


async def test_a_capped_listing_keeps_the_exact_class_count_and_its_counts_add_up_to_its_total_on_every_page(pg_db, monkeypatch) -> None:
    """12 rows the viewer reads by class (counted by the counters) and 6 records it reads by their own grant (plus the group, by its own): with the cap at 4 the scan of the
    own-grant rows stops at 4, so the total is 12 + 4, a lower bound that says so, and the counts by type add up to it. The service carries both on its cursor, so every
    page of the listing reports the same counts, and the same total until the rows shown pass it: then the total is the rows shown, never fewer."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )
    from tests.permissions.kh_layer import _Config

    p, org = prov(pg_db), new_org()
    await _group_world(p, pg_db, org, 12)
    own = await _own_records(p, org, 6)
    await flip(pg_db, org)
    await counts.run(pg_db, org)
    exact_totals(monkeypatch, on=False)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 4)
    monkeypatch.setenv("PG_KG_COUNTERS", "1")
    page = await _page(p, org, "u1", granted_ids=["g1", *own])
    assert page["total"] == 16 and page["totalCapped"] is True
    assert sum(page["counts"].values()) == page["total"] and page["counts"]["record"] >= 12

    service = KnowledgeHubService(logging.getLogger("kg-counts"), p, _Config())
    seen, cursor, shown = [], None, 0
    for _ in range(10):
        with ctx(org):
            got = await service.get_nodes(user_id="user-1", org_id=org, parent_id="app1", parent_type="app", flattened=True, include=["counts"], limit=5,
                                          sort_by="name", sort_order="asc", **({"cursor": cursor} if cursor else {}))
        assert got.success, got
        shown += len(got.items)
        seen.append((got.pagination.totalItems, got.pagination.totalCapped, got.counts.total, tuple(sorted((c.label, c.count) for c in got.counts.items))))
        assert got.pagination.totalItems == got.counts.total == max(16, shown) and got.pagination.totalCapped is True, seen
        cursor = got.pagination.nextCursor
        if not cursor:
            break
    assert len(seen) > 1 and len({items for *_, items in seen}) == 1, seen      # one breakdown for the whole listing
    assert sum(n for _, n in seen[0][3]) == seen[0][0] == 16 and shown == 19


async def test_a_restore_keeps_no_counter_and_the_seed_counts_the_restored_rows(pg_db) -> None:
    """A restore (db.restore_window) inserts an org's exported rows as the restore role, with the triggers on. Its kg.records rows add no delta and the exported counter
    rows are not kept, so the connector carries no mark that it was counted whole: the worker's seed counts it again from the restored rows."""
    p, src, dst = prov(pg_db), new_org(), new_org()
    await world2(p, src)
    await run(p, src, await everything2(p, src))
    await counts.run(pg_db, src)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        tables = {t: [dict(r) for r in await con.fetch(f"SELECT * FROM kg.{t} WHERE org_id = $1", src)] for t in ("node_keys", "projection_state", "counts", "records")}
        assert tables["counts"] and tables["records"]
        await con.execute("INSERT INTO kernel.restore_window (org, until) VALUES ($1, now() + interval '1 hour')", dst)
        try:
            async with con.transaction():
                await con.execute("SET LOCAL ROLE pipeshub_restore")
                for t, rows in tables.items():
                    cols = list(rows[0])
                    await con.executemany(f"INSERT INTO kg.{t} ({', '.join(cols)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(cols)))})",
                                          [[dst if c == "org_id" else r[c] for c in cols] for r in rows])
        finally:
            await con.execute("DELETE FROM kernel.restore_window WHERE org = $1", dst)
        assert await con.fetchval("SELECT count(*) FROM kg.counts WHERE org_id = $1", dst) == 0
        assert await con.fetchval("SELECT count(*) FROM kg.records WHERE org_id = $1", dst) == len(tables["records"])
    finally:
        await con.close()
    assert await counts.run(pg_db, dst)                                          # every restored connector is counted whole again
    truth, held, unfolded = await state(p, dst)
    assert truth and held == truth and unfolded == 0
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:                                                                         # and its rows, new to the statistics, ask the worker to analyze kg
        assert await con.fetchval("SELECT count(*) FROM kg.analyze_requests WHERE org_id = $1", dst) == 1
    finally:
        await con.close()


async def test_a_connector_copied_again_at_the_current_projection_epoch_keeps_its_counters_equal_to_count_star(pg_db) -> None:
    """A connector an older projection code copied: epoch 5 wrote no kind-3 links (every PARENT_CHILD parent), and records arrived since that its copy does not hold. The
    worker's bootstrap finds the copy differs from the graph and leaves the connector on the walk; it is copied again from the start (``backfill(restart=True)``) at the current
    epoch and promoted. Every row the drain and the copy write goes through the counter trigger, so the counters the connector was counted whole with equal count(*) afterwards."""
    from app.services.graph_db.postgres.kg import backfill as bf
    from app.services.graph_db.postgres.kg import bootstrap
    from app.services.graph_db.postgres.kg.drainer import drain_org
    from app.services.graph_db.postgres.kg.model import CODE_EPOCH, LINK_PARENT_CHILD

    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await flip(pg_db, org)
    await counts.run(pg_db, org)
    late = [f"late{i}" for i in range(3)]
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        assert await con.fetchval("SELECT count(*) FROM kg.counts WHERE org_id = $1 AND facet = 0", org)        # counted whole before the copy
        assert await con.fetchval("SELECT count(*) FROM kg.links WHERE org_id = $1 AND kind = $2", org, LINK_PARENT_CHILD)
        # what epoch-5 code left: no kind-3 links, and its epoch on the connectors
        await con.execute("DELETE FROM kg.links WHERE org_id = $1 AND kind = $2", org, LINK_PARENT_CHILD)
        await con.execute("UPDATE kg.projection_state SET code_epoch = 5 WHERE org_id = $1 AND app_sk <> 0", org)        # not 7: the bootstrap fills an epoch 7 copy in place
        with ctx(org):
            await p.batch_upsert_nodes([{"_key": i, "recordName": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for i in late], "records")
            await p.batch_create_edges([edge("fold", "records", i, "records", relationshipType="PARENT_CHILD") for i in late], "nodeRelations")
        await drain_org(pg_db, org)
        with ctx(org):
            await bootstrap.bring_to_enforce(pg_db, org, {})                     # the copy of epoch 5 differs from the graph: on the walk
        assert await con.fetchval("SELECT mode FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.id = 'app1'", org) != "enforce"
        for app in ("app1", "app2"):
            out = await bf.backfill(pg_db, org, app, restart=True)
            assert out.flipped, (app, out)
            await bf.promote(pg_db, org, app)
        assert await con.fetchval("SELECT count(*) FROM kg.projection_state WHERE org_id = $1 AND app_sk <> 0 AND NOT (mode = 'enforce' AND code_epoch = $2)", org, CODE_EPOCH) == 0
        # copied again: the kind-3 links of the rows the old copy already held are back (the drain alone only projects what changed since, the late records)
        assert await con.fetchval("""SELECT count(*) FROM kg.links l JOIN kg.records r ON r.org_id = l.org_id AND r.sk = l.child_sk
            WHERE l.org_id = $1 AND l.kind = $2 AND NOT r.id = ANY($3::text[])""", org, LINK_PARENT_CHILD, late)
        assert await con.fetchval("SELECT count(*) FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = ANY($2::text[])", org, late) == len(late)
    finally:
        await con.close()
    truth, held, _ = await state(p, org)
    assert truth and held == truth
    await fold_all(pg_db, org)
    truth, held, unfolded = await state(p, org)
    assert held == truth and unfolded == 0


async def test_records_with_the_parent_and_grant_rule_keep_the_counters_equal_to_count_star(pg_db) -> None:
    """A live record under a folder its viewer reads by a grant of the folder's own becomes PARENT_AND_GRANT, then RESTRICTED: the records writer takes the rule,
    the record moves to a class of its own and back, and the counters by class follow it, folded or not."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await run(p, org, await everything2(p, org))
    with ctx(org):
        await p.batch_create_edges([edge("f1", "records", "fold", "records")], "inheritPermissions")
        await p.batch_create_edges([edge("u1", "users", "fold", "records", type="USER", role="READER")], "permission")
    for rule in ("PARENT_AND_GRANT", "RESTRICTED", "PARENT_AND_GRANT"):
        await run(p, org, await update_node(p, org, "records", "f1", isDeleted=False, accessRule=rule) | {("records", "fold")})

        async def stored(tx) -> str | None:
            return await tx.fetchval("SELECT rule FROM kg.records WHERE org_id = $1 AND id = 'f1'", org)
        with ctx(org):
            assert await p._q(stored, None) == rule
        truth, held, _ = await state(p, org)
        assert held == truth
    await fold_all(pg_db, org)
    truth, held, unfolded = await state(p, org)
    assert held == truth and unfolded == 0
