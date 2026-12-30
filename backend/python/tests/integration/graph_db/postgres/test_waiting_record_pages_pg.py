"""The keyset page of the waiting records on the PostgreSQL graph store (pg-runtime).

The cases are those of ``tests/integration/graph_db/test_waiting_record_pages_real_backends.py`` (backend-matrix runs them on Neo4j and ArangoDB),
run here on PostgreSQL with the ``world`` fixture limited to that store, so that each CI job runs exactly the stores it starts. Needs PG_CORE_URL (a
migrated database, PG_POOLER=none); without it the case fails under CI and skips locally.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.core.org_context import for_org
from app.services.graph_db.postgres.records import WAITING_READ_PLAN
from tests.integration.graph_db import test_waiting_record_pages_real_backends as shared
from tests.integration.graph_db.waiting_pages_support import (
    analyze_as_owner,
    leaves_autovacuum_off,
    make_statistics_stale,
    record_doc,
    restore_autovacuum,
    world_fixture,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

world = world_fixture(("postgres",))

# Every case of the shared file, by name, so that a case added there runs here too.
globals().update({name: case for name, case in vars(shared).items() if name.startswith("test_")})


async def page_buffers(world: shared.World, sql: str, *args: object, ordered: bool = True, calls: int = 3) -> int:
    """Shared buffers (hit + read) of the least of ``calls`` calls of ``sql`` after one that warms the session, all in one connection, as
    ``shared.postgres_buffers`` measures the page. A call on a connection that has not run the function yet also reads the catalog entries of
    the partitioned table, over a thousand buffers whatever the page: calls each in a unit of their own can land on such connections in turn.
    ``ordered`` runs them with sorting off, as the provider's call path does."""
    async def measure(tx: Any) -> list[int]:  # noqa: ANN401
        if ordered:
            await tx.execute(WAITING_READ_PLAN)
        got = []
        for _ in range(calls + 1):
            rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)
            plan = (json.loads(rows[0][0]) if isinstance(rows[0][0], str) else rows[0][0])[0]["Plan"]
            got.append(int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0)))
        return got[1:]

    with for_org(world.org, job="t"):
        return min(await world.provider._q(measure, None))


@pytest.mark.pg_table_lock           # changes the planner statistics and the storage settings of the shared graph.nodes leaves
async def test_the_waiting_reads_keep_their_plan_under_the_statistics_a_bulk_load_leaves(world) -> None:
    """The statistics say the table is empty (analyzed as its owner before the load, autovacuum off for the leaves, nothing after): the planner then takes a scan
    of the primary key and sorts every record of the org per page, thousands of buffers where the walk of the partial index reads dozens. Called as they are (no
    setting), the functions do that in some runs (the planner does not always flip); through the provider's call path (sorting off for the transaction) they keep the walk
    of the index in every run, which is what is asserted."""
    import os
    import time

    c = world.connector("c1")
    now = int(time.time() * 1000)
    try:
        await analyze_as_owner(world, leaves_autovacuum=False)
        docs = [record_doc(world.key(f"q{i:05d}"), world.org, c, "QUEUED", queuedAtTimestamp=now - 7_200_000 + i) for i in range(2000)]
        docs += [record_doc(world.key(f"d{i:05d}"), world.org, world.connector(f"c{i % 5}"), "QUEUED", queuedAtTimestamp=now, retryNotBefore=now - 1000 - i, deferralPending=True) for i in range(2000)]
        docs += [record_doc(world.key(f"u{i:05d}"), world.org, c, "NOT_STARTED", queuedAtTimestamp=now, strandRepublish=True, origin="UPLOAD") for i in range(2000)]
        docs += [record_doc(world.key(f"f{i:07d}"), world.org if i % 2 else world.other_org, world.connector(f"c{i % 20}"), "COMPLETED", queuedAtTimestamp=now - 9_000_000) for i in range(int(os.environ.get("WAITING_PLAN_FILLER", "120000")))]
        docs += [record_doc(world.key(f"w{i:06d}"), world.org, world.connector(f"c{i % 20}"), "QUEUED", queuedAtTimestamp=now) for i in range(20_000)]
        await world.seed(docs)
        await make_statistics_stale(world)
        calls = {
            "page": ("SELECT node_id FROM graph.records_waiting_page($1, 'QUEUED', '', 100)", (c,)),
            "due": ("SELECT node_id FROM graph.records_waiting_split('due', $1, 'QUEUED', $2, 0, '', 100)", (c, float(now - 3_600_000))),
            "deferral": ("SELECT node_id FROM graph.records_waiting_split('deferral', '', 'QUEUED', $1, 0, '', 100)", (float(now),)),
            "upload": ("SELECT node_id FROM graph.records_waiting_split('upload', $1, 'NOT_STARTED', 0, 0, '', 100)", (c,)),
        }

        bound = 3 * 100 + 50
        plain = {k: await page_buffers(world, sql, *a, ordered=False) for k, (sql, a) in calls.items()}
        ordered = {k: await page_buffers(world, sql, *a) for k, (sql, a) in calls.items()}
        print(f"\nreads as called (stale statistics): {plain}; through the provider's call path: {ordered}")   # the planner does not always flip: the first is for the record
        # The page, the deferral and the upload seek read a page's worth. The due seek reads in the order of its index, and the connector cannot be an index condition
        # under row-level security, so it also steps over the waiting rows of the connectors that sort before it (here about a thousand of c0): bounded by the waiting
        # set, never by the store (the completed rows are not in the index), and well under what the plan with a sort reads.
        assert all(v <= bound for k, v in ordered.items() if k != "due"), f"a read through the provider's call path read too much: {ordered} (as called: {plain})"
        assert ordered["due"] <= 2000, f"the due seek read {ordered['due']} buffers (as called: {plain})"
    finally:
        await restore_autovacuum(world)


async def test_the_due_and_deferral_seeks_cost_a_page_at_any_depth_into_a_connector(world) -> None:
    """The cursor of a seek carries a lower bound on the clock, so the index starts at the cursor: a page deep into a connector's due rows reads as little as the first."""
    import os
    import time

    c = world.connector("deep")
    now = int(time.time() * 1000)
    n = int(os.environ.get("WAITING_DEPTH_ROWS", "20000"))
    base = now - 10 * 86_400_000
    docs = [record_doc(world.key(f"q{i:06d}"), world.org, c, "QUEUED", queuedAtTimestamp=base + i, retryNotBefore=base + i, deferralPending=True) for i in range(n)]
    await world.seed(docs)
    depth = n - 100
    after_clock, after_id = float(base + depth - 1), world.key(f"q{depth - 1:06d}")
    due = await page_buffers(world, "SELECT node_id FROM graph.records_waiting_split('due', $1, 'QUEUED', $2, $3, $4, 100)", c, float(now), after_clock, after_id)
    deferral = await page_buffers(world, "SELECT node_id FROM graph.records_waiting_split('deferral', '', 'QUEUED', $1, $2, $3, 100)", float(now), after_clock, after_id)
    bound = 3 * 100 + 50
    assert due <= bound and deferral <= bound, f"a page {depth} rows deep read {due} (due) and {deferral} (deferral) buffers"


@pytest.mark.pg_table_lock           # vacuums and analyzes the shared graph.nodes leaves
async def test_a_deep_due_page_keeps_to_its_index_after_an_earlier_backlog_has_drained(world: shared.World) -> None:
    """A large backlog leaves the indexes of the waiting records with many pages and few rows, so the planner counts several pages for a row of the index the
    page is ordered by, and fewer for the shorter one that holds the same rows by connector. With the full sort off alone it then read all of a connector's
    rows by the shorter one and sorted them for every page (19,900 rows for this one)."""
    import os
    import time

    import asyncpg

    now = int(time.time() * 1000)
    base = now - 10 * 86_400_000

    def waiting(tag: str, connector: str, n: int) -> list[dict[str, Any]]:
        return [record_doc(world.key(f"{tag}{i:06d}"), world.org, connector, "QUEUED", queuedAtTimestamp=base + i, retryNotBefore=base + i, deferralPending=True) for i in range(n)]

    async with leaves_autovacuum_off(world):
        await world.seed(waiting("b", world.connector("earlier"), 20_000))
        with for_org(world.org, job="t"):
            await world.provider._q(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE coll = 'records' AND id >= $1", world.key("b000050")), None, write=True)
        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"].replace("postgresql+psycopg://", "postgresql://"))
        try:
            await con.execute("VACUUM (ANALYZE) graph.nodes")
        finally:
            await con.close()
        c = world.connector("deep")
        await world.seed(waiting("q", c, 20_000))
        due = await page_buffers(world, "SELECT node_id FROM graph.records_waiting_split('due', $1, 'QUEUED', $2, $3, $4, 100)", c, float(now), float(base + 19_899), world.key("q019899"))
    assert due <= 3 * 100 + 50, f"a page 19,900 rows deep read {due} buffers"


async def test_the_split_seek_measure_holds_one_session_when_every_unit_gets_a_new_connection(world: shared.World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The measure of a split seek's page is not the catalog load of the connections it runs on. The deep-page case failed in CI with 1,673 buffers
    for a due page whose plan reads about a dozen: each of its calls, in a unit of its own, had landed on a connection that had not run the function.
    Here every unit gets a new connection, the worst the pool can do."""
    import time

    c = world.connector("c1")
    now = int(time.time() * 1000)
    await world.seed([record_doc(world.key(f"q{i:04d}"), world.org, c, "QUEUED", queuedAtTimestamp=now - 7_200_000 + i) for i in range(200)])
    db = world.provider._db
    run = db.run

    async def on_a_new_connection(fn: Any, **opts: Any) -> Any:  # noqa: ANN401
        await db._pool.expire_connections()
        return await run(fn, **opts)

    monkeypatch.setattr(db, "run", on_a_new_connection)
    due = await page_buffers(world, "SELECT node_id FROM graph.records_waiting_split('due', $1, 'QUEUED', $2, 0, '', 100)", c, float(now))
    assert due <= 3 * 100 + 50, f"a due page measured on new connections read {due} buffers"


async def test_the_buffer_measure_excludes_a_fresh_sessions_catalog_load(world: shared.World) -> None:
    """The measure of the page's cost holds one session: a call on a fresh connection reads the partitioned table's catalog entries, which is
    an order of magnitude more than the page and has nothing to do with it (the case that measured calls over the pool failed with 5,117
    buffers for a page of 100 rows, while the plan was the partial index's)."""
    c = world.connector("c1")
    pool = world.provider._db._pool
    await pool.expire_connections()          # the next call is on a new connection
    with shared.for_org(world.org, job="test"):
        cold = await world.provider._q(lambda tx: shared.explained_buffers(tx, c, None), None)
    await pool.expire_connections()
    warm = await shared.postgres_buffers(world, c, None)
    assert cold > 3 * shared.PAGE_ROWS, f"a fresh session's first call read {cold} buffers: the premise of measuring in one session no longer holds"
    assert warm <= 3 * shared.PAGE_ROWS, f"a warm call of the page read {warm} buffers"


async def test_the_report_of_a_failed_bound_names_the_server_the_partitions_and_the_plan(world: shared.World) -> None:
    """The cost case prints this when the bound fails, so that a CI log alone shows which plan the page took."""
    await world.seed([shared.record_doc(world.key(f"w{i:05d}"), world.org, world.connector("c1"), shared.QUEUED) for i in range(50)])
    report = await shared.postgres_plan_report(world, world.connector("c1"), world.key("w00010"))
    assert "report failed" not in report, report
    assert report.startswith("server ") and "partitions of graph.nodes" in report and "Buffers:" in report and "Scan" in report, report


async def test_a_connector_id_and_a_cursor_of_more_than_200_characters_are_read_by_the_plain_statement(world) -> None:
    """The vetted function refuses such an input; the split reader's plain statement reads the same rows in the same order, for the due and upload kinds,
    with the long id as the connector and, in a second walk, as the cursor (a page of one row at a time)."""
    import time

    long_connector = "c" * 201
    now = int(time.time() * 1000)
    keys = [world.key(f"{'k' * 190}{i:02d}") for i in range(4)]            # ids past 200 characters, so a cursor on one is refused too
    docs = [record_doc(k, world.org, long_connector, "QUEUED", queuedAtTimestamp=now - 7_200_000 + i) for i, k in enumerate(keys)]
    docs += [record_doc(world.key(f"u{i}"), world.org, long_connector, "NOT_STARTED", queuedAtTimestamp=now, strandRepublish=True, origin="UPLOAD") for i in range(3)]
    await world.seed(docs)

    async def walk(kind: str, status: str, limit: int, connector: str | None = long_connector) -> list[str]:
        got: list[str] = []
        cursor = None
        while True:
            with for_org(world.org, job="test"):
                page = await world.provider.get_waiting_split_page(world.org, kind, status, connector, float(now - 3_600_000), cursor, limit)
            got += [d["_key"] for d in page]
            if len(page) < limit:
                return got
            cursor = (page.last_clock or 0, page.last_key) if kind != "upload" else (0, page.last_key)

    for limit in (1, 2, 10):
        assert await walk("due", "QUEUED", limit) == sorted(keys), limit
        assert await walk("upload", "NOT_STARTED", limit) == sorted(world.key(f"u{i}") for i in range(3)), limit

    # A short connector with a long cursor id: the walk switches from the function to the plain statement mid-walk.
    short = world.connector("short")
    short_keys = [world.key(f"{'s' * 195}{i:02d}") for i in range(4)]
    await world.seed([record_doc(k, world.org, short, "QUEUED", queuedAtTimestamp=now - 7_200_000 + i) for i, k in enumerate(short_keys)])
    for limit in (1, 2, 10):
        assert await walk("due", "QUEUED", limit, short) == sorted(short_keys), limit

    # The deferral kind: waits that end before the bound, with ids past 200 characters.
    wait_keys = [world.key(f"{'d' * 195}{i:02d}") for i in range(4)]
    await world.seed([
        record_doc(k, world.org, short, "QUEUED", queuedAtTimestamp=now, retryNotBefore=now - 7_200_000 + i, deferralPending=True) for i, k in enumerate(wait_keys)
    ])
    for limit in (1, 2, 10):
        assert await walk("deferral", "QUEUED", limit, None) == sorted(wait_keys), limit
