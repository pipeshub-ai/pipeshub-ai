"""The relink of classified records reads each record's classify stage state, and probes for its department edge, by key, under the application's
role (row-level security on the bound org) and whatever the statistics say: a read of the org's stage states per page made a page cost the org's
whole step history, so a large org passed the statement timeout and the start-up step failed at every start; a read of the department edges per
record made each page cost every edge the run had written before it.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL (to analyse and to clear statistics), PG_POOLER=none.
"""
from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

import app.core.db.uow as uow
from app.services.graph_db.departments import ensure_org_departments
from tests.support import plan_gate

from .pg_support import new_org
from .test_grants import in_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

RECORDS, PAGE = 20000, 1000      # every record: its completed classify state and three more steps' states; a large org decides the plan
SITE = "pipeshub:graph.relink_classified_departments "
UNDO_SITE = "pipeshub:graph.relink_classified_departments_undo "
RELEASE_SITE = "pipeshub:graph.relink_classified_departments_release "
PARTITIONS = "SELECT relid FROM pg_partition_tree('graph.nodes'::regclass) UNION ALL SELECT relid FROM pg_partition_tree('graph.edges'::regclass)"


@pytest.fixture
async def classified(pg_db) -> AsyncIterator[str]:
    org = new_org()
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'records', 'r' || lpad(i::text, 6, '0'), jsonb_build_object('orgId', $1::text, 'virtualRecordId', 'v' || i, 'contentRev', '1')
            FROM generate_series(1, $2::int) i""", org, RECORDS), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'stageStates', 'v' || i || ':1:' || st, jsonb_build_object('orgId', $1::text, 'stage', st, 'status', 'COMPLETED', 'virtualRecordId', 'v' || i,
                   'rev', '1', 'output', CASE WHEN st = 'classify' THEN '{"departments": ["Sales"]}' END)
            FROM generate_series(1, $2::int) i, unnest(ARRAY['classify', 'embed', 'entities', 'parse']) st""", org, RECORDS), write=True)
        # the org's other edges, ten a record: the planner weighs a key range of the record's edges against the size of the edge table
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'permission', 'users', 'u' || u, 'records', 'r' || lpad(i::text, 6, '0'), 'USER', '{}'::jsonb
            FROM generate_series(1, $2::int) i, generate_series(1, 10) u""", org, RECORDS), write=True)
        yield org
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
    # statistics of the tables as the other tests find them, without these rows (and with what the test cleared put back), while the folder
    # lock the test holds still keeps the other tests waiting
    await _admin("ANALYZE graph.nodes, graph.edges")


async def _admin(sql: str) -> None:
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute(sql)
    finally:
        await admin.close()


def _stage_state_reads(plan: Any) -> list[dict]:  # noqa: ANN401
    """The plan's reads of graph.nodes that select stage states."""
    return [n for n in plan_gate.scans(plan, "nodes")
            if "stageStates" in " ".join(str(n.get(k, "")) for k in ("Index Cond", "Filter", "Recheck Cond"))
            or any("stageStates" in cond or "stage" in name for name, cond in plan_gate.bounds(n))]


@pytest.mark.pg_table_lock           # analyses the shared nodes table and clears its statistics
async def test_the_relink_reads_stage_states_and_probes_edges_by_key_with_and_without_statistics(pg_provider, classified, monkeypatch) -> None:
    org = classified
    ran: list[tuple] = []
    real = uow.Tx._run

    undo: list[tuple] = []
    release: list[tuple] = []

    async def spy(self, op, sql, *args, internal=False) -> object:
        if SITE in sql[:120]:
            ran.append((sql, args))
        if UNDO_SITE in sql[:120]:
            undo.append((sql, args))
        if RELEASE_SITE in sql[:120]:
            release.append((sql, args))
        return await real(self, op, sql, *args, internal=internal)

    with in_org(org):
        await ensure_org_departments(pg_provider, org)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        assert await pg_provider.relink_classified_departments(org, batch_size=PAGE) == {"linked": RECORDS, "pending": 0}
        monkeypatch.setattr(uow.Tx, "_run", real)
    sql, args = ran[0]
    release_sql, release_args = release[0]      # the edges are settled by the edge's key too, however many a page has
    undo_sql, undo_args = undo[0]      # every page linked, so every page ran its undo

    async def explain(tx) -> dict[str, Any]:
        out = {}
        await tx._con.execute("PREPARE q(text, text, int, bigint) AS " + sql)
        await tx._con.execute("PREPARE u(text, text[]) AS " + undo_sql)
        await tx._con.execute("PREPARE w(text, text, text) AS " + release_sql)
        ids = "ARRAY[" + ", ".join(f"'{i}'" for i in undo_args[1]) + "]::text[]"
        for mode in ("force_custom_plan", "force_generic_plan"):
            await tx._con.execute(f"SET LOCAL plan_cache_mode = {mode}")
            out[mode] = json.loads(await tx._con.fetchval(
                f"EXPLAIN (FORMAT JSON) EXECUTE q('{args[0]}', '', {int(args[2])}, {int(args[3])})"))
            out[f"undo {mode}"] = json.loads(await tx._con.fetchval(
                f"EXPLAIN (FORMAT JSON) EXECUTE u('{undo_args[0]}', {ids})"))
            out[f"release {mode}"] = json.loads(await tx._con.fetchval(
                f"EXPLAIN (FORMAT JSON) EXECUTE w('{release_args[0][0][0]}', '{release_args[0][0][1]}', '{release_args[0][0][2]}')"))
        await tx._con.execute("DEALLOCATE w")
        await tx._con.execute("DEALLOCATE q")
        await tx._con.execute("DEALLOCATE u")
        return out

    async def plans() -> dict[str, Any]:
        with in_org(org):
            t = await pg_provider.begin_transaction([], [])
            try:
                return await pg_provider._txn(t).run(explain)
            finally:
                await pg_provider.rollback_transaction(t)

    await _admin("ANALYZE graph.nodes, graph.edges")
    seen = {("analysed", mode): plan for mode, plan in (await plans()).items()}
    # as after a restore, before autovacuum analyses: no column statistics (the row counts are there, written by the index builds); the
    # fixture analyses again once its rows are gone
    await _admin(f"DELETE FROM pg_statistic WHERE starelid IN ({PARTITIONS})")
    seen |= {("no statistics", mode): plan for mode, plan in (await plans()).items()}

    for case, plan in seen.items():
        if "release" in case[1]:
            # one edge by its whole key, in either plan: a set of keys in one statement was planned, without statistics, as a read of the
            # org's department edges
            assert not (bad := plan_gate.unkeyed(plan, "edges", r"\bfrom_id = ")), (case, bad)
            assert plan_gate.scans(plan, "edges"), (case, "no read of the edge")
            continue
        if "undo" in case[1]:
            # the page's edges, their records and the records' stage states, each read by its key; the org's departments (a few dozen)
            # may be read whole
            assert not (bad := plan_gate.unkeyed(plan, "edges", r"\bfrom_id = ")), (case, bad)
            unkeyed = [n for n in plan_gate.scans(plan, "nodes") if not plan_gate.keyed(n, r"\bid = ")]
            assert all(plan_gate.bounds(n) and all("'departments'" in c for _, c in plan_gate.bounds(n)) for n in unkeyed), (
                case, [plan_gate.bounds(n) or n["Node Type"] for n in unkeyed])
            continue
        assert not [n["Node Type"] for n in plan_gate.scans(plan, "nodes") if not plan_gate.bounds(n)], (case, "a read of graph.nodes with no index")
        reads = _stage_state_reads(plan)
        assert reads, (case, "no read of the stage states in the plan")
        for scan in reads:
            assert plan_gate.keyed(scan, r"\bid = ", r"nodes_.*pkey"), (case, scan["Node Type"], plan_gate.bounds(scan))
        # explained after the run linked every record: the check for a record's department edge is a lookup by the record, not a read of
        # the edges the run wrote
        probes = plan_gate.scans(plan, "edges")
        assert probes, (case, "no read of the department edges in the plan")
        assert not (bad := plan_gate.unkeyed(plan, "edges", r"\bfrom_id = ")), (case, bad)
