"""Version times on PostgreSQL: the scenarios of ``tests/support/version_time_world.py`` (the Neo4j and ArangoDB leg is
``test_source_version_time_real_backends.py``), and the partial index of the records that owe a read: built by the
migration, idempotent, and the one the vetted page and count read."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.core.org_context import OrgContext, bind
from tests.support import version_time_world as vt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from .pg_support import new_org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

INDEX = "nodes_record_version_time_pending"


@contextlib.asynccontextmanager
async def _world(pg_provider: object, org: str | None = None) -> AsyncIterator[vt.World]:
    org = org or new_org()
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        w = await vt.seed(pg_provider, org, f"drive-{uuid.uuid4().hex[:10]}")
        try:
            yield w
        finally:
            with contextlib.suppress(Exception):
                await vt.cleanup(w)


async def test_carry_on_every_write_path(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.carry_on_every_write_path(w)


async def test_a_connector_without_version_times_writes_no_keys(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.a_reader_that_reads_none_writes_no_keys(w)


async def test_empty_revision_never_carries(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.empty_revision_never_carries(w)


async def test_old_writer_revision_change_reads_pending(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.old_writer_revision_change_reads_pending(w)


async def test_the_api_serves_only_valid_times(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.api_serves_only_valid_times(w)


async def test_the_pending_seek(pg_provider) -> None:
    async with _world(pg_provider) as w:
        other = await vt.seed(pg_provider, w.org_id, f"drive-other-{uuid.uuid4().hex[:10]}")
        try:
            await vt.pending_seek(w, other)
        finally:
            with contextlib.suppress(Exception):
                await vt.cleanup(other)


async def test_the_pending_seek_never_reads_another_orgs_records(pg_provider) -> None:
    """Row-level security: the same connector id in another org is not this org's."""
    async with _world(pg_provider) as stranger:
        record = stranger.file("theirs", "r1")
        vt.mark_version_time_pending(record)
        await stranger.write(record)
        shared_id = stranger.connector_id
    org = new_org()
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        mine = await vt.seed(pg_provider, org, shared_id)
        try:
            assert await mine.graph.get_version_time_pending_page(shared_id, 10) == []
            assert await mine.graph.count_version_time_pending(shared_id) == 0
        finally:
            with contextlib.suppress(Exception):
                await vt.cleanup(mine)


async def test_the_runner_drains_a_connector(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.runner_drains_a_connector(w)


async def test_carry_on_move_and_rename_paths(pg_provider, caplog: pytest.LogCaptureFixture) -> None:
    async with _world(pg_provider) as w:
        with caplog.at_level(logging.WARNING):
            await vt.carry_on_move_and_rename_paths(w)
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


async def test_the_demand_lane_is_read_first(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.demand_lane_is_read_first(w)


async def test_empty_and_null_revisions_settle_once(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.empty_and_null_revisions_settle_once(w)


async def test_drift_is_found_and_read(pg_provider) -> None:
    async with _world(pg_provider) as w:
        await vt.drift_is_found_and_read(w)


@pytest.fixture
async def admin() -> AsyncIterator[asyncpg.Connection]:
    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        pytest.skip("set PG_ADMIN_URL (scripts/prepare_pg_test_db.sh writes it) to read the catalog and plans")
    conn = await asyncpg.connect(url)
    try:
        yield conn
    finally:
        await conn.close()


async def test_the_migration_built_the_partial_index(admin) -> None:
    rows = await admin.fetch(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'graph' AND tablename = 'nodes' AND indexname = $1", INDEX,
    )
    assert len(rows) == 1
    definition = rows[0]["indexdef"]
    assert "sourceVersionPendingAt" in definition and "IS NOT NULL" in definition
    # Keyed by the connector in ucs_basic, as the vetted reads compare it: no other index of the table has that key.
    assert "((doc ->> 'connectorId'::text)) COLLATE ucs_basic" in definition, definition


async def test_running_the_migration_again_changes_nothing(admin) -> None:
    """``db.migrate`` on a database already at this head builds nothing again and reports no violation (the index is found valid)."""
    url, python = os.environ.get("PG_TEST_MIGRATE_URL"), os.environ.get("PG_TEST_MAINTAIN_PYTHON")
    if not (url and python):
        pytest.skip("set PG_TEST_MIGRATE_URL and PG_TEST_MAINTAIN_PYTHON (scripts/prepare_pg_test_db.sh writes them)")
    before = await admin.fetch("SELECT indexrelid::regclass::text AS name FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname LIKE $1", f"{INDEX}%")
    backend = Path(__file__).resolve().parents[5]
    done = subprocess.run([python, "-m", "db.migrate"], cwd=backend, env={**os.environ, "PG_MIGRATE_URL": url},
                          capture_output=True, text=True, timeout=600, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    after = await admin.fetch("SELECT indexrelid::regclass::text AS name FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname LIKE $1", f"{INDEX}%")
    assert sorted(r["name"] for r in after) == sorted(r["name"] for r in before) and before


PLAN_SAMPLES = 5


async def _function_plans(admin: asyncpg.Connection, org: str, connector: str) -> list[str]:
    """The plans of the vetted page's own statement (first page and a cursor page), as the server ran them: auto_explain of the
    nested statement, under the role and org the provider runs it with. Not an EXPLAIN of a hand-written twin, which plans
    without the function's row-level security and can differ from it."""
    notes: list[str] = []
    admin.add_log_listener(lambda _c, msg: notes.append(msg.message))
    await admin.execute("LOAD 'auto_explain'")
    await admin.execute("SET auto_explain.log_min_duration = 0; SET auto_explain.log_nested_statements = on; "
                        "SET auto_explain.log_level = notice")
    plans = []
    for args in ((), (100_000, "r0100000")):
        notes.clear()
        async with admin.transaction():
            await admin.execute("SET LOCAL ROLE pipeshub_connectors")
            await admin.execute("SELECT set_config('app.org_id', $1, true)", org)
            placeholders = ", ".join(f"${i}" for i in range(3, 3 + len(args)))
            rows = await admin.fetch(f"SELECT node_id FROM graph.records_version_time_pending($1, $2{', ' if args else ''}{placeholders})",
                                     connector, 200, *args)
        assert len(rows) == 200
        plans.append(next(n for n in notes if "graph.nodes" in n))
    await admin.execute("RESET auto_explain.log_level; RESET auto_explain.log_nested_statements; RESET auto_explain.log_min_duration")
    return plans


@pytest.mark.pg_table_lock           # analyses the shared nodes table
async def test_the_page_reads_the_partial_index(admin) -> None:
    """At a realistic size (200,000 records of one connector, one in a hundred owed) the vetted page, with the planner's default
    settings, reads the partial index in its order on every page, whatever ANALYZE's sample: never another (org, connector)
    index with a sort over the connector's whole range. Checked on the plan the function itself ran, over several samples."""
    org = new_org()
    connector = f"drive-{uuid.uuid4().hex[:10]}"
    try:
        await admin.execute(
            """INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'records', 'r' || lpad(i::text, 7, '0'), jsonb_build_object('connectorId', $2::text, 'orgId', $1::text, 'recordName', 'x',
                'externalParentId', 'p' || (i % 50))
                || CASE WHEN i % 100 = 0 THEN jsonb_build_object('sourceVersionPendingAt', i) ELSE '{}'::jsonb END
            FROM generate_series(1, 200000) AS i""", org, connector)
        for _ in range(PLAN_SAMPLES):
            await admin.execute("ANALYZE graph.nodes")
            for plan in await _function_plans(admin, org, connector):
                used = re.findall(r" using (\S+)", plan)
                assert used and all(name.endswith(INDEX) for name in used) and "Sort" not in plan, (
                    "the page was not served from the partial index of the records that owe a read; the function's plan:\n" + plan)
    finally:
        await admin.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)


async def test_stored_times_are_integers(pg_provider: object) -> None:
    async with _world(pg_provider) as w:
        await vt.stored_times_are_integers(w)
