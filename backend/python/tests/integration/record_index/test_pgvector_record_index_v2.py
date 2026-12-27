"""The record index's fenced writer of document v2 on PostgreSQL, against the migrated schema through PgBouncer in
transaction mode: the shared conformance cases, the keyword column against the typed values, and the plan mode of the
keyset listing.

Run: KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> KERNEL_TEST_MIGRATE_PYTHON=<venv with
backend/db/requirements.txt> pytest tests/integration/record_index/test_pgvector_record_index_v2.py -m integration
--basetemp=/tmp/x  (a short base: the cluster's socket path must stay under 104 bytes on macOS)
"""
from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.services.vector_db.pgvector import record_index as pg_index
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.pgvector import PgVectorService
from app.services.vector_db.pgvector.scope import org_scope
from app.services.vector_db.record_index import (
    ATTRIBUTE_PART_FIELDS,
    stale_marker_scope,
)
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)
from tests.integration.record_index.interleavings import interleavings
from tests.integration.record_index.random_schedules import (
    run_random_schedules,
    schedule_seeds,
)
from tests.integration.record_index.store_cases import store_cases
from tests.unit.modules.record_index.conformance import Case, conformance_cases, doc

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Mapping, Sequence

    import asyncpg

    from app.core.db import Tx
    from app.services.vector_db.record_index import FencedWriteOutcome, IndexWriterV2

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
async def store(env) -> AsyncIterator[PgVectorService]:  # noqa: F811
    port = env.start_bouncer(pool_size=8)
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port),
                                                      pool_max=8, placement="none"))
    svc.env = env
    yield svc
    await svc.disconnect()


async def write_scope(writer: IndexWriterV2, org_id: str, record_ids: Sequence[str], payload: Mapping[str, Any]) -> None:
    """A scope writer's write: scope fields only, as the indexing role, under row security."""
    if set(payload) & set(ATTRIBUTE_PART_FIELDS):
        raise ValueError("a scope write names an attribute field")

    async def write(tx: Tx) -> None:
        await tx.execute("UPDATE retrieval.record_index_v2 SET scope = scope || $3::jsonb WHERE org_id = $1 AND record_id = ANY($2::text[])",
                         org_id, list(record_ids), json.dumps(dict(payload)))

    with org_scope(org_id):
        await writer._db.run(write, write=True)


async def admin_fetch(store: PgVectorService, query: str, *args: object) -> list:
    conn = await store.env.admin()
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


@pytest.mark.parametrize("case", conformance_cases(), ids=lambda c: c.__name__)
async def test_conformance(case: Case, store: PgVectorService) -> None:
    writer = store.record_index_writer()
    assert (await writer.ensure_collection()).ok
    await case(writer, write_scope)


@pytest.mark.parametrize("case", interleavings(), ids=lambda c: c.__name__)
async def test_interleaving(case, store: PgVectorService) -> None:
    await case(store.record_index_writer(), write_scope)


@pytest.mark.parametrize("case", store_cases(), ids=lambda c: c.__name__)
async def test_store_case(case, store: PgVectorService) -> None:
    await case(store.record_index_writer(), write_scope)


@pytest.mark.timeout(5400)
async def test_random_schedules_end_with_no_violation(store: PgVectorService) -> None:
    violations = await run_random_schedules(store.record_index_writer(), write_scope, seeds=schedule_seeds())
    assert violations == []


async def test_the_write_is_one_statement_that_refuses_a_stale_fence_in_the_store() -> None:
    """One INSERT … ON CONFLICT … DO UPDATE … WHERE per page: the refusal is the store's, not a read before the write."""
    sql = pg_index._WRITE
    assert sql.count("ON CONFLICT (org_id, record_id) DO UPDATE SET") == 1
    assert "WHERE (t.fence < EXCLUDED.fence OR (t.fence = EXCLUDED.fence AND t.doc_hash IS DISTINCT FROM EXCLUDED.doc_hash AND $3))" in sql
    assert "scope =" not in sql.split("DO UPDATE SET", 1)[1], "an attribute write never sets the scope part"


_SCANS = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Index Scan", "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan")


def _nodes(plan: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


def assert_the_update_arm_probes_the_primary_key(plan: Mapping[str, Any]) -> None:
    """The update arm reads the table only by primary-key probes on both columns: no sequential scan, and every scan
    of the table is an index scan whose condition names ``record_id``."""
    arm = next((n for n in _nodes(plan) if n.get("Subplan Name") == "CTE upd"), None)
    assert arm is not None, "the plan has no update arm"
    scans = [n for n in _nodes(arm) if n["Node Type"] in _SCANS
             and (n.get("Relation Name") == "record_index_v2" or str(n.get("Index Name", "")).startswith("record_index_v2"))]
    assert scans, "the update arm does not read the table"
    assert not any(n["Node Type"] == "Seq Scan" for n in scans), scans
    probes = [n for n in scans if n["Node Type"] in ("Index Scan", "Index Only Scan", "Bitmap Index Scan")]
    assert probes and all(n.get("Index Name") == "record_index_v2_pkey" and "record_id" in n.get("Index Cond", "")
                          for n in probes), probes


async def _update_arm_plan(conn: asyncpg.Connection, org: str, *, mode: str, settings: Sequence[str] = ()) -> Mapping[str, Any]:
    rows = [{"record_id": f"r{i}", "connector_id": "c", "fence": 2, "doc_hash": "h", "tombstone": False, "deleted_at": None,
             "attr_kw": [], "attr_present": [], "attrs": {}, "part": {}, "scope": None} for i in range(1, 101)]
    async with conn.transaction():
        await conn.execute(f"SET LOCAL plan_cache_mode = {mode}")
        for setting in settings:
            await conn.execute(f"SET LOCAL {setting} = off")
        await conn.execute(f"PREPARE update_arm_probe(text, jsonb, boolean) AS {pg_index._WRITE}")
        try:
            explained = await conn.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE update_arm_probe('{org}', $${json.dumps(rows)}$$, false)")
        finally:
            await conn.execute("DEALLOCATE update_arm_probe")
    return json.loads(explained)[0]["Plan"]


@pytest.mark.parametrize("mode", ["force_custom_plan", "force_generic_plan"])
async def test_the_update_arm_probes_the_primary_key_on_both_columns_for_an_org_the_statistics_do_not_know(
        store: PgVectorService, mode: str) -> None:
    """Statistics taken before an org's rows arrived estimate it at one row: the update arm must still look its rows up by
    record id, not walk every row of the org once per page. The check is shown to reject a plan without index scans.

    Only the custom-plan case reproduces the bug: a custom plan sees the org id, and the planner estimates an id the
    statistics do not hold at one row. Production writes reach PostgreSQL through PgBouncer as unnamed one-shot
    statements, so they are planned as custom plans. A generic plan estimates ``org_id = $1`` at the table's average rows per org and
    drives from the page, so the old statement's generic plan was already the good one. The generic case guards that
    the fix holds there too; it does not reproduce the bug."""
    known, new = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    conn = await store.env.admin()
    try:
        await conn.execute("INSERT INTO retrieval.record_index_v2 (org_id, record_id, connector_id, fence) "
                           "SELECT $1, 'r' || g, 'c', 1 FROM generate_series(1, 5000) g", known)
        await conn.execute("ANALYZE retrieval.record_index_v2")
        await conn.execute("INSERT INTO retrieval.record_index_v2 (org_id, record_id, connector_id, fence) "
                           "SELECT $1, 'r' || g, 'c', 1 FROM generate_series(1, 5000) g", new)
        assert_the_update_arm_probes_the_primary_key(await _update_arm_plan(conn, new, mode=mode))
        without_index_scans = await _update_arm_plan(
            conn, new, mode=mode, settings=("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"))
        with pytest.raises(AssertionError):
            assert_the_update_arm_probes_the_primary_key(without_index_scans)
    finally:
        await conn.close()


async def test_every_statement_by_record_id_probes_the_primary_key_for_an_org_the_statistics_do_not_know(store: PgVectorService) -> None:
    """The same state for the rest of a page's statements, as the service sends them (its role, row security, custom plans):
    the reads by record id, the lock, and both arms of the write that look stored rows up."""
    known, new = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    conn = await store.env.admin()
    try:
        for org in (known, new):
            await conn.execute("INSERT INTO retrieval.record_index_v2 (org_id, record_id, connector_id, fence) "
                               "SELECT $1, 'r' || g, 'c', 1 FROM generate_series(1, 5000) g", org)
            if org == known:
                await conn.execute("ANALYZE retrieval.record_index_v2")
    finally:
        await conn.close()
    ids = [f"r{i}" for i in range(1, 101)]
    page = json.dumps([{"record_id": rid, "connector_id": "d", "fence": 2, "doc_hash": "h", "tombstone": False, "deleted_at": None,
                        "attr_kw": [], "attr_present": [], "attrs": {}, "part": {}, "scope": {} if i % 2 else None} for i, rid in enumerate(ids)])
    statements = {"present": (pg_index._PRESENT, ids), "read": (pg_index._READ, ids), "lock": (pg_index._LOCK, ids), "write": (pg_index._WRITE, page, False)}

    async def explain(tx: Tx) -> dict[str, Any]:
        return {name: json.loads(await tx.fetchval("EXPLAIN (FORMAT JSON) " + sql, new, *args))[0]["Plan"] for name, (sql, *args) in statements.items()}

    with org_scope(new):
        plans = await store.record_index_writer()._db.run(explain, write=True, custom_plan=True)
    for name, plan in plans.items():
        scans = [n for n in _nodes(plan) if n["Node Type"] in _SCANS and n["Node Type"] != "Bitmap Heap Scan"
                 and (n.get("Relation Name") == "record_index_v2" or str(n.get("Index Name", "")).startswith("record_index_v2"))]
        assert len(scans) == (2 if name == "write" else 1), (name, scans)
        assert all(n.get("Index Name") == "record_index_v2_pkey" and "record_id" in n.get("Index Cond", "") for n in scans), (name, scans)


async def test_a_page_whose_rows_are_held_past_the_lock_wait_is_unproven(store: PgVectorService) -> None:
    """Another unit holds the row: the page is not written, and nothing proves it superseded, so it comes back unproven
    for the projector to write again."""
    writer = store.record_index_writer()
    org = uuid.uuid4().hex[:24]
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=1)], insert_scope=stale_marker_scope)
    conn = await store.env.admin()
    try:
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM retrieval.record_index_v2 WHERE org_id = $1 AND record_id = 'r1' FOR UPDATE", org)
            out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=2, kw=["a=2"])], insert_scope=stale_marker_scope)
    finally:
        await conn.close()
    assert out.unproven == {"r1"} and not out.written and not out.superseded
    again = await writer.upsert_attributes_fenced([doc(org, "r1", rev=2, kw=["a=2"])], insert_scope=stale_marker_scope)
    assert again.written == {"r1"}


async def test_a_purge_that_waits_on_a_takeover_leaves_the_new_connectors_document(store: PgVectorService) -> None:
    """Connector A's purge picks r1 by its snapshot while B's takeover of r1 is uncommitted; when the purge gets the row
    lock, the row is B's, and it stays."""
    writer = store.record_index_writer()
    org = uuid.uuid4().hex[:24]
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=1)], insert_scope=stale_marker_scope)
    taker, watcher = await store.env.admin(), await store.env.admin()
    try:
        async with taker.transaction():
            await taker.execute("UPDATE retrieval.record_index_v2 SET connector_id = 'conn-b' WHERE org_id = $1 AND record_id = 'r1'", org)
            purge = asyncio.create_task(writer.purge(org, "conn-a"))
            deadline = time.monotonic() + 30
            while not await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%record_index_v2.purge%'"):
                assert not purge.done(), "the purge did not wait on the takeover"
                assert time.monotonic() < deadline, "the purge never waited on the takeover"
                await asyncio.sleep(0.02)
        assert await purge == 0
    finally:
        await taker.close()
        await watcher.close()
    rows = await admin_fetch(store, "SELECT connector_id FROM retrieval.record_index_v2 WHERE org_id = $1", org)
    assert [r["connector_id"] for r in rows] == ["conn-b"]


async def test_the_keyset_listing_is_planned_for_its_arguments(store: PgVectorService, monkeypatch) -> None:
    """A generic plan of a keyset listing reads far more than it returns: the listing runs with a custom plan."""
    writer = store.record_index_writer()
    seen: list[dict] = []
    real = writer._db.run

    async def spy(fn: object, **opts: object) -> object:
        seen.append(opts)
        return await real(fn, **opts)

    monkeypatch.setattr(writer._db, "run", spy)
    await writer.versions(uuid.uuid4().hex[:24], "c", after=None, limit=10)
    assert seen == [{"custom_plan": True}]

    org = uuid.uuid4().hex[:24]

    async def mode(tx: Tx) -> str:
        return await tx.fetchval("SELECT current_setting('plan_cache_mode')")

    with org_scope(org):
        assert await real(mode, custom_plan=True) == "force_custom_plan"


def _generated(org: str, n: int, rng: random.Random) -> tuple[list, dict[str, dict[str, list[str]]]]:
    """Documents with one or two keyword keys of up to three values each, some keys missing, plus numbers."""
    docs, truth = [], {}
    for i in range(n):
        values: dict[str, list[str]] = {}
        for key in ("status", "team", "label"):
            if rng.random() < 0.7:
                values[key] = sorted(rng.sample(["a", "b", "c", "d", "e"], rng.randint(1, 3)))
        kw = [f"{k}={v}" for k, vs in sorted(values.items()) for v in vs]
        d = doc(org, f"r{i:04d}", rev=1, kw=kw)
        nums = [{"k": "points", "v": rng.randint(0, 9)}] if rng.random() < 0.5 else []
        part = dict(d.attributes) | {"attr_present": sorted(values) + (["points"] if nums else []), "attr_num": nums}
        docs.append(type(d)(d.org_id, d.record_id, d.connector_id, part))
        truth[d.record_id] = values
    return docs, truth


async def test_the_keyword_column_and_the_typed_values_agree_with_negation_and_missing(store: PgVectorService) -> None:
    """Every keyword equality and terms filter compiles to ``attr_kw``; ``attrs`` must give the same records for the
    same condition, negated or not, and a missing key must agree with ``attr_present``."""
    writer = store.record_index_writer()
    org, rng = uuid.uuid4().hex[:24], random.Random(13)
    docs, truth = _generated(org, 400, rng)
    out = await writer.upsert_attributes_fenced(docs, insert_scope=stale_marker_scope)
    assert len(out.written) == 400
    checked = 0
    for _ in range(60):
        key = rng.choice(["status", "team", "label"])
        values = sorted(rng.sample(["a", "b", "c", "d", "e", "zz"], rng.randint(1, 4)))
        terms = [f"{key}={v}" for v in values]
        expected = {rid for rid, vs in truth.items() if set(vs.get(key, ())) & set(values)}
        missing = {rid for rid, vs in truth.items() if key not in vs}
        by_kw = {r[0] for r in await admin_fetch(store, f"SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND {pg_index.keyword_terms(2)}", org, terms)}
        by_attrs = {r[0] for r in await admin_fetch(store, "SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND attrs->'k'->$2 ?| $3::text[]", org, key, values)}
        not_kw = {r[0] for r in await admin_fetch(store, f"SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND NOT {pg_index.keyword_terms(2)}", org, terms)}
        not_attrs = {r[0] for r in await admin_fetch(store, "SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND NOT coalesce(attrs->'k'->$2 ?| $3::text[], false)", org, key, values)}
        miss_present = {r[0] for r in await admin_fetch(store, "SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND NOT attr_present @> ARRAY[$2]", org, key)}
        miss_attrs = {r[0] for r in await admin_fetch(store, "SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND NOT (attrs->'k' ? $2)", org, key)}
        assert by_kw == by_attrs == expected
        assert not_kw == not_attrs == set(truth) - expected
        assert miss_present == miss_attrs == missing
        checked += 1
    nums = {r[0] for r in await admin_fetch(store, "SELECT record_id FROM retrieval.record_index_v2 WHERE org_id = $1 AND attrs @? '$.n.points[*] ? (@ >= 5)'", org)}
    assert nums == {d.record_id for d in docs if any(e["v"] >= 5 for e in d.attributes["attr_num"])}
    assert checked == 60


async def test_a_page_written_by_sixteen_writers_at_once_loses_no_update(store: PgVectorService) -> None:
    """Pages of one window hold disjoint ids, but a reprojection can race the feed: every record ends at its highest
    fence whatever order sixteen writers apply their pages in."""
    import asyncio

    writer = store.record_index_writer()
    org, rng = uuid.uuid4().hex[:24], random.Random(5)
    ids = [f"r{i:03d}" for i in range(200)]
    pages = [[doc(org, rid, rev=rng.randint(1, 50), kw=[f"v={rng.randint(0, 9)}"]) for rid in rng.sample(ids, 100)] for _ in range(64)]
    best: dict[str, Any] = {}
    for page in pages:
        for d in page:
            if d.record_id not in best or d.fence > best[d.record_id].fence:
                best[d.record_id] = d
    sem = asyncio.Semaphore(16)

    async def one(page: list) -> FencedWriteOutcome:
        # As the projector does: a page whose rows another page held too long comes back unproven and is written again.
        while page:
            async with sem:
                out = await writer.upsert_attributes_fenced(page, insert_scope=stale_marker_scope)
            page = [d for d in page if d.record_id in out.unproven]
        return out

    await asyncio.gather(*(one(p) for p in pages))
    stored = await writer.read(org, list(best))
    assert {rid: s["fence"] for rid, s in stored.items()} == {rid: d.fence for rid, d in best.items()}
    for rid, d in best.items():
        same_fence = [p for p in pages for x in p if x.record_id == rid and x.fence == d.fence]
        assert stored[rid]["attr_kw"] in [[x.attributes["attr_kw"][0]] for p in same_fence for x in p if x.record_id == rid]
