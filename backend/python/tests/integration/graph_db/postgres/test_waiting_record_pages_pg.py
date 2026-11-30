"""The keyset page of the waiting records on the PostgreSQL graph store (pg-runtime).

The cases are those of ``tests/integration/graph_db/test_waiting_record_pages_real_backends.py`` (backend-matrix runs them on Neo4j and ArangoDB),
run here on PostgreSQL with the ``world`` fixture limited to that store, so that each CI job runs exactly the stores it starts. Needs PG_CORE_URL (a
migrated database, PG_POOLER=none); without it the case fails under CI and skips locally.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import test_waiting_record_pages_real_backends as shared
from tests.integration.graph_db.waiting_pages_support import analyze_as_owner, make_statistics_stale, record_doc, restore_autovacuum, world_fixture

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

world = world_fixture(("postgres",))

# Every case of the shared file, by name, so that a case added there runs here too.
globals().update({name: case for name, case in vars(shared).items() if name.startswith("test_")})


async def test_the_waiting_reads_keep_their_plan_under_the_statistics_a_bulk_load_leaves(world) -> None:  # noqa: ANN001, F811
    """The statistics say the table is empty (analyzed as its owner before the load, autovacuum off for the leaves, nothing after): the planner then takes a scan
    of the primary key and sorts every record of the org per page, thousands of buffers where the walk of the partial index reads dozens. Called as they are (no
    setting), the functions do that in some runs (the planner does not always flip); through the provider's call path (sorting off for the transaction) they keep the walk
    of the index in every run, which is what is asserted."""
    import json
    import os
    import time

    from app.core.org_context import for_org
    from app.services.graph_db.postgres.records import _ordered_by_the_index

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

        async def buffers(sql: str, args: tuple, ordered: bool) -> int:
            best = None
            for _ in range(3):
                with for_org(world.org, job="t"):
                    if ordered:
                        rows = await world.provider._q(lambda tx: _ordered_by_the_index(tx, ("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)), None)
                    else:
                        rows = await world.provider._q(lambda tx: tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args), None)
                plan = (json.loads(rows[0][0]) if isinstance(rows[0][0], str) else rows[0][0])[0]["Plan"]
                b = int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))
                best = b if best is None else min(best, b)
            return best

        bound = 3 * 100 + 50
        plain = {k: await buffers(sql, a, False) for k, (sql, a) in calls.items()}
        ordered = {k: await buffers(sql, a, True) for k, (sql, a) in calls.items()}
        print(f"\nreads as called (stale statistics): {plain}; through the provider's call path: {ordered}")   # the planner does not always flip: the first is for the record
        # The page, the deferral and the upload seek read a page's worth. The due seek reads in the order of its index, and the connector cannot be an index condition
        # under row-level security, so it also steps over the waiting rows of the connectors that sort before it (here about a thousand of c0): bounded by the waiting
        # set, never by the store (the completed rows are not in the index), and well under what the plan with a sort reads.
        assert all(v <= bound for k, v in ordered.items() if k != "due"), f"a read through the provider's call path read too much: {ordered} (as called: {plain})"
        assert ordered["due"] <= 2000, f"the due seek read {ordered['due']} buffers (as called: {plain})"
    finally:
        await restore_autovacuum(world)


async def test_the_due_and_deferral_seeks_cost_a_page_at_any_depth_into_a_connector(world) -> None:  # noqa: ANN001, F811
    """The cursor of a seek carries a lower bound on the clock, so the index starts at the cursor: a page deep into a connector's due rows reads as little as the first."""
    import json
    import os
    import time

    from app.core.org_context import for_org
    from app.services.graph_db.postgres.records import _ordered_by_the_index

    c = world.connector("deep")
    now = int(time.time() * 1000)
    n = int(os.environ.get("WAITING_DEPTH_ROWS", "20000"))
    base = now - 10 * 86_400_000
    docs = [record_doc(world.key(f"q{i:06d}"), world.org, c, "QUEUED", queuedAtTimestamp=base + i, retryNotBefore=base + i, deferralPending=True) for i in range(n)]
    await world.seed(docs)
    async def buffers(sql: str, *args: object) -> int:
        best = None
        for _ in range(3):                       # the least of three warm calls: the first reads the function's plan and the catalogs
            with for_org(world.org, job="t"):
                rows = await world.provider._q(lambda tx: _ordered_by_the_index(tx, ("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)), None)
            plan = (json.loads(rows[0][0]) if isinstance(rows[0][0], str) else rows[0][0])[0]["Plan"]
            b = int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))
            best = b if best is None else min(best, b)
        return best

    depth = n - 100
    after_clock, after_id = float(base + depth - 1), world.key(f"q{depth - 1:06d}")
    due = await buffers("SELECT node_id FROM graph.records_waiting_split('due', $1, 'QUEUED', $2, $3, $4, 100)", c, float(now), after_clock, after_id)
    deferral = await buffers("SELECT node_id FROM graph.records_waiting_split('deferral', '', 'QUEUED', $1, $2, $3, 100)", float(now), after_clock, after_id)
    bound = 3 * 100 + 50
    assert due <= bound and deferral <= bound, f"a page {depth} rows deep read {due} (due) and {deferral} (deferral) buffers"
