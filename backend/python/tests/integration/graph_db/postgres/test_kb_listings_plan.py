"""A folder's listing on PostgreSQL keeps its plan under the statistics a bulk load leaves, against a real database.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none, and PG_ADMIN_URL (a superuser) to hold the statistics.
"""
from __future__ import annotations

import json
import os
import time
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.graph_db.postgres import kb_listings
from app.services.graph_db.postgres.kg.reader import seeks
from tests.support import plan_gate

from .test_identity import w as _identity_world  # noqa: F401
from .test_kb import folder, kb
from .test_kb_listings import item

if TYPE_CHECKING:
    from .test_access import World

pytestmark = pytest.mark.integration

_LEAVES = ("SELECT relid FROM pg_partition_tree('graph.nodes') WHERE isleaf UNION ALL SELECT relid FROM pg_partition_tree('graph.edges') WHERE isleaf")
FILES = 520
PAGE = 500


@pytest.fixture
def w(request: pytest.FixtureRequest) -> World:
    return request.getfixturevalue("_identity_world")


async def _admin() -> asyncpg.Connection:
    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        message = "PG_ADMIN_URL (a superuser) is needed to hold the statistics of the graph tables"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return await asyncpg.connect(url.replace("postgresql+psycopg://", "postgresql://"))


@pytest.mark.pg_table_lock           # changes the planner statistics and the storage settings of the shared graph.nodes and graph.edges leaves
@pytest.mark.timeout(600)
async def test_a_folder_page_costs_its_own_rows_right_after_a_bulk_load(w: World) -> None:
    """A folder of 520 files and three subfolders, loaded with autovacuum off for the leaves and listed with no analyse since, on leaves whose statistics
    hold three rows on all their pages: what a large delete that was vacuumed leaves, the load then filling the free space without new pages. Each file's
    folder test then read every isOfType edge of the org and, for each, every file of the org: 36 s for the first page, 13 ms once analysed. Each page
    must stay a read of the folder's own rows, in time and in buffers."""
    admin = await _admin()
    leaves = await admin.fetch(f"SELECT c.oid, c.relname, c.reltuples, c.relpages FROM ({_LEAVES}) t JOIN pg_class c ON c.oid = t.relid")
    try:
        for leaf in leaves:
            await admin.execute(f"ALTER TABLE graph.{leaf['relname']} SET (autovacuum_enabled = false)")
        await kb(w, orgId=w.org)
        await folder(w, "big", orgId=w.org)
        for i in range(3):
            await folder(w, f"big-sub-{i}", parent="big", orgId=w.org)
        for i in range(FILES):
            await item(w, f"f{i:04d}", "big", orgId=w.org)
        await admin.execute(f"UPDATE pg_class SET reltuples = 3, relpages = greatest(pg_relation_size(oid) / 8192, 1) WHERE oid IN ({_LEAVES})")

        listed, took = [], []
        for skip in (0, PAGE):
            t = time.perf_counter()
            page = await w.p.get_folder_children("kb1", "big", skip, PAGE, level=1)
            took.append(time.perf_counter() - t)
            listed += [r["id"] for r in page["records"]]
        assert sorted(listed) == [f"f{i:04d}" for i in range(FILES)], len(listed)

        async def plan(tx, sort_key: int) -> dict:
            async with seeks(tx):           # as the provider runs it
                rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + kb_listings._FOLDER_RECORDS,
                                      w.org, "big", None, None, None, None, None, sort_key, True, 0, PAGE - 3)
            return (json.loads(rows[0][0]) if isinstance(rows[0][0], str) else rows[0][0])[0]["Plan"]

        plans = {key: await w.p._q(lambda tx, key=key: plan(tx, key), None) for key in (1, 4)}     # by name, and by size (a file read per record)
    finally:
        for leaf in leaves:      # put back what this test changed: the next tests plan with the statistics they found
            await admin.execute(f"ALTER TABLE graph.{leaf['relname']} RESET (autovacuum_enabled)")
            await admin.execute("UPDATE pg_class SET reltuples = $2, relpages = $3 WHERE oid = $1", leaf["oid"], leaf["reltuples"], leaf["relpages"])
        await admin.close()
    read = {key: int(p.get("Shared Hit Blocks", 0)) + int(p.get("Shared Read Blocks", 0)) for key, p in plans.items()}
    print(f"\nfolder pages on stale statistics: {[round(t, 3) for t in took]} s; buffers of the records statement by sort key: {read}")
    # every node by its id and every edge by its source (a range of one value): a read bounded by the org alone is what grew with the org per file
    unkeyed = {key: plan_gate.violations(p, {"nodes": r"\bid = ", "edges": r"\bfrom_id >= "}) for key, p in plans.items()}
    assert unkeyed == {1: [], 4: []}, unkeyed
    # The page time is printed, not gated: a wall-clock bound fails on a busy runner with the right plan. The buffers the
    # statement reads are the same cost counted without the clock (36 s for the first page before, on 17 million buffers).
    assert all(v <= 40 * FILES for v in read.values()), read      # about 15 a file by name, 21 by size; 17 million before
