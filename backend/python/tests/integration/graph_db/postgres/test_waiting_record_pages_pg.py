"""The keyset page of the waiting records on the PostgreSQL graph store (pg-runtime).

The cases are those of ``tests/integration/graph_db/test_waiting_record_pages_real_backends.py`` (backend-matrix runs them on Neo4j and ArangoDB),
run here on PostgreSQL with the ``world`` fixture limited to that store, so that each CI job runs exactly the stores it starts. Needs PG_CORE_URL (a
migrated database, PG_POOLER=none); without it the case fails under CI and skips locally.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import test_waiting_record_pages_real_backends as shared
from tests.integration.graph_db.waiting_pages_support import world_fixture

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

world = world_fixture(("postgres",))

# Every case of the shared file, by name, so that a case added there runs here too.
globals().update({name: case for name, case in vars(shared).items() if name.startswith("test_")})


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
