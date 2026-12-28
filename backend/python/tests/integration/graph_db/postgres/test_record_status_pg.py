"""The indexing status of each record in a row of its own (``graph.record_status``, graph_0053): the records of before the table are read in once, a page a unit (``record_status.run``), and the knowledge hub's
status filter asks the documents until all of them are in, and then the table, by its keys. What the writes of a record do to its row is tested with the schema (``backend/db/tests/test_graph.py``).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.services.graph_db.postgres import kh_listing, record_status
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg.locks import LOCK_CLASS
from app.services.graph_db.postgres.kg.reader import seeks
from tests.support import plan_gate

from .pg_support import new_org, read_statuses, statements
from .test_kg_read import _admin, _bound, flip
from .test_kh_listing_flat import _seed_states, asks, ctx, prov, seed, walk

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

NEWEST, BY_NAME = {"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "ASC"}


async def _read(sql: str, *args: object) -> list[tuple]:
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return [tuple(r) for r in await con.fetch(sql, *args)]
    finally:
        await con.close()


async def _rows(org: str) -> dict[str, tuple]:
    return {r[0]: r[1:] for r in await _read("SELECT id, connector_id, status, updated_ms FROM graph.record_status WHERE org_id = $1", org)}


async def _before(org: str) -> None:
    """The records of ``org`` as the migration found them: none has a row."""
    await _admin("DELETE FROM graph.record_status WHERE org_id = $1", org)
    await _admin("DELETE FROM graph.record_status_sweeps WHERE org_id = $1", org)
    record_status._whole.discard(org)


async def _org_node(org: str) -> None:
    await _admin("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'organizations', $1, jsonb_build_object('id', $1::text))", org)


async def _marks(org: str) -> int:
    return (await _read("SELECT count(*) FROM graph.record_status_sweeps WHERE org_id = $1", org))[0][0]


async def _kept(db: Any, org: str) -> bool:  # noqa: ANN401
    with _bound(org):
        return await db.run(lambda tx: record_status.kept(tx, org))


async def test_the_records_of_before_the_table_are_read_in_once_a_page_a_unit(pg_db, monkeypatch) -> None:
    """In the order of their ids, each pass from where the last one ended. A row that a writer has put in meanwhile stays: it is of the page's commit or of a later one. The last page asks for new statistics
    of the table, once; an organisation with no record has nothing to ask them for."""
    async def asked(org: str) -> int:
        return (await _read("SELECT count(*) FROM kg.analyze_requests WHERE org_id = $1", org))[0][0]
    p, org = prov(pg_db), new_org()
    await _seed_states(p, pg_db, org)
    await _admin("DELETE FROM kg.analyze_requests WHERE org_id = $1", org)
    want = await _rows(org)
    assert len(want) == 40
    await _before(org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r0012", "indexingStatus": "FAILED"}], "records")
    await _admin("UPDATE graph.record_status SET status = 'NEWER' WHERE org_id = $1", org)
    monkeypatch.setattr(record_status, "PAGE", 15)
    monkeypatch.setattr(record_status, "UNITS_PER_PASS", 1)
    stopped = asyncio.Event()
    stopped.set()
    assert await record_status.run(pg_db, org, stop=stopped) == 0 and len(await _rows(org)) == 1
    passes = [(await record_status.run(pg_db, org), len(await _rows(org)), await _kept(pg_db, org), await asked(org)) for _ in range(4)]
    assert passes == [(1, 15, False, 0), (1, 30, False, 0), (0, 40, True, 1), (0, 40, True, 1)]
    assert await _rows(org) == want | {"r0012": ("app1", "NEWER", want["r0012"][2])}
    with statements(monkeypatch) as seen:
        assert await record_status.run(pg_db, org) == 0
    assert not seen, seen      # an idle pass asks nothing about an organisation that is read in
    bare = new_org()
    await _org_node(bare)
    assert not await _kept(pg_db, bare) and await record_status.run(pg_db, bare) == 0 and await _kept(pg_db, bare) and not await asked(bare)


async def test_a_record_is_dated_as_kg_dates_it_by_its_writes_and_by_the_read_of_before(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    times = [(100, 5), (0, 5), (None, 150), (None, None), (200.5, 5), (-7.5, 5), (2 ** 63 - 1, 5), (2 ** 63, 5), (10 ** 25, 5), (True, 5), ("soon", 5), (None, "soon")]
    await seed(p, pg_db, org, len(times) + 1, promote=False)
    for i, (source, ingest) in enumerate(times):
        await _admin("UPDATE graph.nodes SET doc = doc || $3::jsonb WHERE org_id = $1 AND coll = 'records' AND id = $2", org, f"r{i:04d}",
                     json.dumps({"sourceLastModifiedTimestamp": source, "updatedAtTimestamp": ingest}))
    await _admin("UPDATE graph.nodes SET doc = doc - 'sourceLastModifiedTimestamp' - 'updatedAtTimestamp' WHERE org_id = $1 AND coll = 'records' AND id = $2", org, f"r{len(times):04d}")
    await flip(pg_db, org)
    by_kg = dict(await _read("SELECT id, updated_ms FROM kg.records WHERE org_id = $1 AND kind = 3", org))
    assert len(by_kg) == len(times) + 1 and {None, 0, 100, 150, 200, -7, 2 ** 63 - 1} == set(by_kg.values())
    assert {k: r[2] for k, r in (await _rows(org)).items()} == by_kg
    await _before(org)
    await read_statuses(pg_db, org)
    assert {k: r[2] for k, r in (await _rows(org)).items()} == by_kg


@pytest.mark.parametrize("holds", ["a_record", "the_organisation"])
async def test_a_page_gives_way_to_a_writer_and_to_another_process_and_is_read_on_a_later_pass(pg_db, holds) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 5, promote=False)
    await _before(org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        async with con.transaction():
            if holds == "a_record":
                await con.execute("UPDATE graph.nodes SET doc = doc || '{\"indexingStatus\": \"FAILED\"}' WHERE org_id = $1 AND coll = 'records' AND id = 'r0002'", org)
            else:
                await con.execute("SELECT pg_advisory_xact_lock($1::int, hashtext($2))", LOCK_CLASS, f"{org}|record_status")
            assert await asyncio.wait_for(record_status.run(pg_db, org), 3) == 0 and not await _rows(org) and not await _kept(pg_db, org)      # (a statement of the service waits 5 s for a lock)
    finally:
        await con.close()
    assert await record_status.run(pg_db, org) == 0 and await _kept(pg_db, org)
    assert {k: r[1] for k, r in (await _rows(org)).items()} == {f"r{i:04d}": "FAILED" if holds == "a_record" and i == 2 else None for i in range(5)}


async def test_the_status_filter_asks_the_documents_until_every_record_is_read_in(pg_db, monkeypatch) -> None:
    """With a row for one record alone, that of a write since the upgrade, and then with all of them, each order lists and counts the same."""
    p, org = prov(pg_db), new_org()
    docs = await _seed_states(p, pg_db, org)
    want = sorted(k for k, d in docs.items() if d["indexingStatus"] == "COMPLETED")
    await _before(org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r0025", "sizeInBytes": 7, "sourceLastModifiedTimestamp": 1009}], "records")
    await flip(pg_db, org)
    await _admin("DELETE FROM graph.record_status_sweeps WHERE org_id = $1", org)
    await _admin("DELETE FROM graph.record_status WHERE org_id = $1 AND id <> 'r0025'", org)
    record_status._whole.discard(org)
    listed = []
    for whole in (False, True):
        if whole:
            await read_statuses(pg_db, org)
        for order in (NEWEST, BY_NAME):
            with statements(monkeypatch) as seen:
                rows, _, first = await walk(p, org, 7, granted_ids=sorted(docs), filters={"indexing_status": ["COMPLETED"]}, **order)
            assert sorted(rows) == want and (first["total"], bool(first.get("totalCapped"))) == (len(want), False), (whole, order)
            assert bool(seen["graph.record_status_sweep"]) and (order == NEWEST or bool(seen["kg.listing_status_ids"]) is whole), (whole, order, seen)
            listed.append(rows)
    assert listed[:2] == listed[2:]


async def test_a_row_that_outlives_its_record_is_neither_listed_nor_counted(pg_db, monkeypatch) -> None:
    """One deleted while the records of before were being read in: the page of the table that has it holds no record of kg's for it."""
    p, org = prov(pg_db), new_org()
    docs = await _seed_states(p, pg_db, org)
    want = sorted(k for k, d in docs.items() if d["indexingStatus"] == "COMPLETED")
    await _admin("INSERT INTO graph.record_status SELECT $1, 'gone' || i, 'app1', 'COMPLETED', 999 + i FROM generate_series(1, 30) i", org)
    for name, value in {"WINDOW_MAX": 6, "ADMITTED_WINDOW_MAX": 6, "NAME_HITS_MAX": 1}.items():
        monkeypatch.setattr(kh_listing, name, value)
    for order in (NEWEST, BY_NAME):
        for asked in (False, True):
            rows, _, _ = await walk(p, org, 7, granted_ids=sorted(docs), filters={"indexing_status": ["COMPLETED"]}, **order)
            with ctx(org):
                page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(docs), filters={"indexing_status": ["COMPLETED"]}, **order), limit=3, exact_total=asked)
            assert sorted(rows) == want and (page["total"], bool(page.get("totalCapped"))) == (len(want), False), (order, asked, page["total"])


async def _erase(p: Any, org: str, budget: int) -> list[int]:  # noqa: ANN401
    pages = []
    with ctx(org):
        while (n := await p.delete_org_data_page(org, budget)):
            pages.append(n)
            assert n <= budget and len(pages) < 200
    return pages


async def test_the_org_erase_leaves_no_status_row_and_no_mark_of_that_org_and_every_one_of_another(pg_db) -> None:
    """Rows that outlived their record go a budget at a time, and the erase answers 0 only with none left. One stopped half way ends clean when it starts again."""
    p, org, other = prov(pg_db), new_org(), new_org()
    for o in (org, other):
        await _seed_states(p, pg_db, o)
        await _admin("INSERT INTO graph.record_status SELECT $1, 'gone' || i, 'app1', 'COMPLETED', i FROM generate_series(1, 7) i", o)
        await read_statuses(pg_db, o)
    kept = await _rows(other)
    assert len(await _rows(org)) == len(kept) == 47 and await _marks(org) == await _marks(other) == 1
    with ctx(org):
        while len(await _rows(org)) != 4:      # the last three rows of a page are of no record: stopped here
            assert await p.delete_org_data_page(org, 3)
    assert await _marks(org) == 1
    assert await _erase(p, org, 3) == [3, 1]
    assert not await _rows(org) and not await _marks(org)
    assert await _erase(p, org, 3) == []
    assert await _rows(other) == kept and await _marks(other) == 1


async def test_the_org_erase_removes_the_mark_of_an_org_with_no_record(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await _org_node(org)
    assert await record_status.run(pg_db, org) == 0 and await _marks(org) == 1
    assert await _erase(p, org, 10) and not await _marks(org)


async def test_a_pass_that_listed_the_org_before_its_erase_writes_nothing_after_it(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 5, promote=False)
    await _before(org)
    await _erase(p, org, 10)
    assert await record_status.run(pg_db, org) == 0
    assert not await _rows(org) and not await _marks(org)


async def test_the_org_erase_waits_for_a_page_being_read_in_and_removes_what_it_wrote(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        async with con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock($1::int, hashtext($2))", LOCK_CLASS, f"{org}|record_status")
            await con.execute("INSERT INTO graph.record_status (org_id, id) VALUES ($1, 'late')", org)
            await con.execute("INSERT INTO graph.record_status_sweeps (org_id, after, done) VALUES ($1, 'late', true)", org)
            erase = asyncio.create_task(_erase(p, org, 10))
            done, _ = await asyncio.wait({erase}, timeout=1)
            assert not done
        assert await erase == [1]
    finally:
        await con.close()
    assert not await _rows(org) and not await _marks(org)


async def test_the_page_before_lists_a_record_whose_new_time_kg_does_not_hold_yet(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    docs = await _seed_states(p, pg_db, org)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 1)
    asked = asks(org, granted_ids=sorted(docs), filters={"indexing_status": ["COMPLETED"]}, **NEWEST)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r0021", "sourceLastModifiedTimestamp": 5000}], "records")      # the oldest one, and no drain
        first = await p.get_knowledge_hub_connector_page_v3(**asked, limit=3)
        second = await p.get_knowledge_hub_connector_page_v3(**asked, limit=3, after={k: first["rows"][-1][k] for k in ("nullRank", "sortKey", "id")})
        back = await p.get_knowledge_hub_connector_page_v3(**asked, limit=3, after={k: second["rows"][0][k] for k in ("nullRank", "sortKey", "id")}, direction="prev")
    assert first["rows"][0]["id"] == "r0021" and [r["id"] for r in back["rows"]] == [r["id"] for r in first["rows"]]


FILLED = 20_000


async def _explain(db: Any, org: str, fetch: Callable, sql: str, *values: object, write: bool = False) -> dict:  # noqa: ANN401
    """What the statement did, run as the listing (or the read of before) runs it: with the service's row-level security, and under the settings ``fetch`` sets."""
    async def go(tx: Any) -> object:  # noqa: ANN401
        return (await fetch(tx, "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *values))[0][0]
    with _bound(org):
        plan = await db.run(go, custom_plan=True, write=write)
    return plan_gate.root(plan)


def _reads(plan: dict) -> list[tuple]:
    return [(n["Node Type"], n["Relation Name"], plan_gate.bounds(n), n["Actual Rows"], n.get("Rows Removed by Filter", 0), n["Actual Loops"]) for n in plan_gate.scans(plan, "")]


def _looked_at(plan: dict, relation: str) -> int:
    return sum(int((n["Actual Rows"] + n.get("Rows Removed by Filter", 0)) * n["Actual Loops"]) for n in plan_gate.scans(plan, relation))


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
@pytest.mark.parametrize("known", [False, True], ids=["before_analyze", "after_analyze"])
async def test_the_statements_of_the_status_filter_read_the_table_by_its_index_and_a_set_of_records_once(pg_db, known) -> None:
    """20,000 records, half of them COMPLETED, in a connector the statistics may know nothing of yet: a page reads a page of the index, and a total the records of the state once, however many rows it meets
    them with (of an organisation the statistics do not know, all of its records once: any index of it looks as good, and so for kg's row of each of a page's records, until the ANALYZE that a load asks for).
    As a loop over that set (what a plan for a row or two of each side is) a total of half a million records would never end."""
    await _admin("ANALYZE kg.records; ANALYZE graph.record_status")
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 40)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, folder, app_sk, class_id, path, name, name_key, name_sort, updated_ms) SELECT $1, 9000000000 + i, 3, 'f' || i, 3, i % 4 = 0, k.sk, r.class_id, "
                 "int8send(k.sk), 'f', 'f', '\\x0066', 5000 + i FROM kg.node_keys k JOIN kg.records r ON r.org_id = $1 AND r.id = 'r0001', generate_series(1, 20000) i WHERE k.org_id = $1 AND k.coll = 1", org)
    await _admin("INSERT INTO graph.record_status SELECT $1, 'f' || i, 'app1', CASE WHEN i % 2 = 0 THEN 'COMPLETED' ELSE 'QUEUED' END, 5000 + i FROM generate_series(1, 20000) i", org)
    if known:
        await _admin("ANALYZE kg.records; ANALYZE graph.record_status")
    (app_sk, class_id), = await _read("SELECT k.sk, r.class_id FROM kg.node_keys k JOIN kg.records r ON r.org_id = $1 AND r.id = 'r0001' WHERE k.org_id = $1 AND k.coll = 1", org)
    viewer = {"plain": [class_id], "own": [], "unvouched": [], "granted": [], "walked": set(), "left": [], "by_sk": False}
    path, half = app_sk.to_bytes(8, "big"), ("app1", ["COMPLETED"])

    def params(most: int | None) -> kgl.Params:
        return kgl.Params([org, app_sk, most])

    def as_a_set(plan: dict) -> bool:
        read = _looked_at(plan, "record_status")
        return read <= FILLED // 2 and not plan_gate.unkeyed(plan, "record_status", r"connector_id = .*status = ", "record_status_listed") if known else read <= FILLED + 40

    def in_its_order(plan: dict, most: int) -> bool:
        return _looked_at(plan, "record_status") <= most and not plan_gate.unkeyed(plan, "record_status", r"connector_id = .*status = ", "record_status_listed")
    for reads, fetch in ((False, kh_listing.indexed_fetch), (True, kh_listing.stored_fetch)):
        for ranges in (None, [(path, kgl.path_end(path), 1)]):
            q = params(None)
            sql = kgl.exact_sql(q, viewer, "", ranges, half, reads=reads)
            with _bound(org):
                counted = await pg_db.run(lambda tx, s=sql, v=q.values, f=fetch: f(tx, s, *v), custom_plan=True)
            assert {(r["kind"], r["folder"]): r["n"] for r in counted} == {(3, False): FILLED // 4, (3, True): FILLED // 4}
            plan = await _explain(pg_db, org, fetch, sql, *q.values)
            assert as_a_set(plan) and _looked_at(plan, "records") <= 2 * (FILLED + 50), (reads, ranges, _reads(plan))
    q = params(None)
    plan = await _explain(pg_db, org, kh_listing.indexed_fetch, kgl.near_count_sql(kgl.near_below(q, viewer, {app_sk: path}, app_sk, {}, None, "sorted", half)), *q.values)
    assert as_a_set(plan), _reads(plan)
    far = {"nullRank": 0, "sortKey": 15000, "id": "f10000"}
    for at, way in ((None, "next"), (far, "next"), (far, "prev")):      # the first page, one far down and the one before it
        q = params(50)
        states = q.add(["COMPLETED", "FAILED"])
        plan = await _explain(pg_db, org, kh_listing.indexed_fetch, kgl.status_page_sql(q, "app1", states, at, "r.app_sk = $2", kgl.class_admit("w", q, viewer), direction=way), *q.values)
        assert in_its_order(plan, 150) and (not known or _looked_at(plan, "records") <= 150), (at, way, _reads(plan))
    plan = await _explain(pg_db, org, kh_listing.indexed_fetch, kgl.STATUS_IDS, org, "app1", ["COMPLETED", "FAILED"], 101)
    assert in_its_order(plan, 101), _reads(plan)


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
@pytest.mark.parametrize("known", [False, True], ids=["before_analyze", "after_analyze"])
async def test_a_page_of_the_records_of_before_is_a_range_of_their_ids(pg_db, known) -> None:
    await _admin("ANALYZE graph.nodes; ANALYZE graph.record_status")
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=False)
    await _before(org)
    if known:
        await _admin("ANALYZE graph.nodes; ANALYZE graph.record_status")

    async def fetch(tx: Any, sql: str, *values: object) -> list:  # noqa: ANN401
        async with seeks(tx):
            return await tx.fetch(sql, *values)
    plan = await _explain(pg_db, org, fetch, record_status.FILL, org, "r0099", 100, write=True)
    assert not plan_gate.violations(plan, {"nodes": r"\bid > "}) and _looked_at(plan, "nodes") <= 100, _reads(plan)
    assert sorted(await _rows(org)) == [f"r{i:04d}" for i in range(100, 200)]
