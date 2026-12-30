"""A person's candidate records, in any order, are read from the person's edges and each record by its key, whatever the statistics are.

The statement joins each entity-relation edge of the person to its record. Three states of the planner's statistics are read:

- none: no column statistics at all (a restore, before autovacuum);
- other orgs: the table's leaves are analysed from other orgs' rows, then this org is bulk loaded (an install that syncs a big org after
  a small one): every estimate for this org is far too low;
- analysed: the statistics are of this org's rows.

On main the planner drove the join from the records and re-read the person's edges once per record (4.6 million buffers for 2,000
records), and read the person's edges and records by their org alone (the index condition held no id).
The read is bounded by what the person has, not by the records of the org. Four statements: the any-order read and the by-key read (the one
``probe_any_readable`` falls back to when the any-order window is full and unreadable), each over the indexed and the listed records.

Two worlds: every person's records interleaved (record i is person i % 200's) at 20,000 records, and each person's records in one block (a
per-user or per-space sync) at 50,000, where a record read through an index on the org alone scans the org's records until it reaches the id.
The buffer bound alone does not tell the fix from main in the analysed state (main reads about 95 buffers there): the gate on how the edges and
the nodes are read is the guard, the bound the backstop for the other states.

Needs a migrated database: PG_CORE_URL, PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import json
import os
import uuid

import asyncpg
import pytest

from app.services.graph_db.postgres.entity_access import (
    _PERSON_ANY_ORDER_LISTED_SQL,
    _PERSON_ANY_ORDER_SQL,
    _PERSON_BY_KEY_LISTED_SQL,
    _PERSON_BY_KEY_SQL,
)
from tests.support import plan_gate

from .test_departments_relink_plan import _admin
from .test_grants import in_org

pytestmark = pytest.mark.integration

PEOPLE = 200
# (name, records, whether each person's records are one block of ids; the last person is read, whose block is last in insertion order). 100 and 250 records of the first person, with their reads: a few hundred
# buffers in every state, about 2,400 at most when other tests left rows in the partition. The driven-from-the-records plan read millions; a
# read of the person's records through an index on the org alone, 50,000.
WORLDS = [("interleaved-20k", 20_000, "interleaved"), ("blocks-50k", 50_000, "blocks"), ("skew-60k", 60_000, "skew")]
MAX_BUFFERS = 5_000
# The by-key read sorts all of a person's edge ids before it reads records (its cost is the person's edges, not the org's records): for 36,000 edges
# about 8,000 buffers; reading the 36,000 records as well, 145,000.
MAX_BUFFERS_SKEW = 15_000


def _buffers(plan: dict) -> int:
    return int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))


async def _load(pg_db, org: str, records: int, people: int, *, layout: str = "interleaved") -> None:
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'records', 'r' || i,
            jsonb_build_object('orgId', $1::text, 'connectorId', 'app', 'isDeleted', false, 'indexingStatus', 'COMPLETED', 'recordType', 'FILE')
            FROM generate_series(0, $2::int - 1) i""", org, records), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'users', 'u' || i,
            jsonb_build_object('orgId', $1::text) FROM generate_series(0, $2::int - 1) i""", org, people), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'entityRelations', 'records', 'r' || i, 'users', 'u' || (CASE WHEN $4 = 'skew' THEN CASE WHEN i % 10 < 6 THEN $3::int - 1 ELSE i % ($3::int - 1) END
                                 WHEN $4 = 'blocks' THEN i / ($2::int / $3::int) ELSE i % $3::int END),
            jsonb_build_object('edgeType', 'AUTHORED_BY') FROM generate_series(0, $2::int - 1) i""", org, records, people, layout), write=True)


async def _erase(pg_db, org: str) -> None:
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def _has_statistics(leaves: list[str]) -> bool:
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return bool(await admin.fetchval("SELECT EXISTS (SELECT 1 FROM pg_statistic WHERE starelid IN (" + ", ".join(f"'{leaf}'::regclass" for leaf in leaves) + "))"))
    finally:
        await admin.close()


async def _row_counts(leaves: list[str]) -> list[tuple[str, int, int, int]]:
    """``(relation, reltuples, relpages, relallvisible)`` of the leaves and their indexes, as the planner reads them."""
    regs = ", ".join(f"'{leaf}'::regclass" for leaf in leaves)
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        rows = await admin.fetch(f"""SELECT c.oid::regclass::text AS rel, c.reltuples::int AS t, c.relpages AS p, c.relallvisible AS v FROM pg_class c
            WHERE c.oid IN ({regs}) OR c.oid IN (SELECT indexrelid FROM pg_index WHERE indrelid IN ({regs}))""")
        return [(r["rel"], r["t"], r["p"], r["v"]) for r in rows]
    finally:
        await admin.close()


async def _restore_row_counts(counts: list[tuple[str, int, int, int]]) -> None:
    await _admin("; ".join(f"UPDATE pg_class SET reltuples = {t}, relpages = {p}, relallvisible = {v} WHERE oid = '{rel}'::regclass"
                           for rel, t, p, v in counts))


async def _leaves(org: str) -> list[str]:
    """The partitions that hold ``org``'s rows (nodes and edges)."""
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return [r[0] for table in ("graph.nodes", "graph.edges")
                for r in await admin.fetch(f"SELECT DISTINCT tableoid::regclass::text FROM {table} WHERE org_id = $1", org)]
    finally:
        await admin.close()


@pytest.mark.pg_table_lock           # writes planner statistics of the two partitions that hold this test's org
@pytest.mark.parametrize("sql", [_PERSON_ANY_ORDER_SQL, _PERSON_ANY_ORDER_LISTED_SQL, _PERSON_BY_KEY_SQL, _PERSON_BY_KEY_LISTED_SQL],
                         ids=["indexed", "listed", "by-key", "by-key-listed"])
@pytest.mark.parametrize("state", ["no statistics", "other orgs", "analysed"])
@pytest.mark.parametrize(("world", "records", "layout"), WORLDS, ids=[w[0] for w in WORLDS])
async def test_the_read_is_bounded_by_the_persons_edges_not_the_orgs_records(
    pg_provider, pg_db, sql: str, state: str, world: str, records: int, layout: str,
) -> None:
    org = uuid.uuid4().hex[:24]
    others = [uuid.uuid4().hex[:24] for _ in range(96)]
    leaves: list[str] = []
    counts: list[tuple[str, int, int, int]] = []
    had_statistics = True
    try:
        await _load(pg_db, org, 1, 1)          # a first row, to know which partitions this org lives in
        leaves = await _leaves(org)
        assert len(leaves) == 2, leaves        # one partition of the nodes and one of the edges: the statistics touched are those two
        had_statistics = await _has_statistics(leaves)
        counts = await _row_counts(leaves)       # as found, before this test's rows (the first one aside)
        if state == "other orgs":
            for other in others:               # every partition holds a few rows of another org when it is analysed
                await _load(pg_db, other, 5, 2)
            await _admin("; ".join(f"ANALYZE {leaf}" for leaf in leaves))
        await _erase(pg_db, org)
        await _load(pg_db, org, records, PEOPLE, layout=layout)
        if state == "no statistics":
            # As after a restore, or an ANALYZE that was rolled back: the row counts are there, the column statistics are not.
            await _admin("DELETE FROM pg_statistic WHERE starelid IN (" + ", ".join(f"'{leaf}'::regclass" for leaf in leaves) + ")")
        elif state == "analysed":
            await _admin("; ".join(f"ANALYZE {leaf}" for leaf in leaves))

        async def explain(tx) -> dict:
            rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, org, org, ["app"], None, None, 10, [f"u{PEOPLE - 1}"], ["AUTHORED_BY"], ["AUTHORED_BY"], [],
                                  *([None] if "$11" in sql else []))
            return json.loads(rows[0][0])[0]["Plan"]

        with in_org(org):
            plan = await pg_db.run(explain)
        what = f"{world}, {state}"
        bound = MAX_BUFFERS_SKEW if layout == "skew" else MAX_BUFFERS
        assert _buffers(plan) <= bound, f"{what}: {_buffers(plan)} buffers (bound {bound}) among {records} records"
        # The guard (the bound above does not tell main from the fix when the statistics are the org's own): the person's edges are read by the
        # person's id, and the nodes (the person's node, each record) by their id, not by the org alone (an index scan, every index scan under a
        # bitmap heap scan, a sequential scan). A read by org alone scans the org's edges or records once per statement or once per record.
        assert not (bad := plan_gate.unkeyed(plan, "edges", r"\b(to_id|from_id)\b")), f"{what}: the edges are not read by the person's id: {bad}"
        assert not (bad := plan_gate.unkeyed(plan, "nodes", r"\bid = ")), f"{what}: the nodes are not read by their id: {bad}"
    finally:
        await _erase(pg_db, org)
        for other in others:
            await _erase(pg_db, other)
        if leaves:
            # The two partitions are left as they were found: analysed again once their rows are gone if they had statistics, and without any
            # (the erased org must not stay their most common value) if they had none.
            if had_statistics:
                await _admin("; ".join(f"ANALYZE {leaf}" for leaf in leaves))
            else:
                await _admin("DELETE FROM pg_statistic WHERE starelid IN (" + ", ".join(f"'{leaf}'::regclass" for leaf in leaves) + ")")
                await _restore_row_counts(counts)      # the row counts too: an ANALYZE or autovacuum of this test's rows wrote them
