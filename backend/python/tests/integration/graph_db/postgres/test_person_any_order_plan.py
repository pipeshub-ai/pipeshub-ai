"""A person's candidate records, in any order, are read from the person's edges and each record by its key, whatever the statistics are.

The statement joins each entity-relation edge of the person to its record. Three states of the planner's statistics are read:

- none: no column statistics at all (a restore, before autovacuum);
- other orgs: the table's leaves are analysed from other orgs' rows, then this org is bulk loaded (an install that syncs a big org after
  a small one): every estimate for this org is far too low;
- analysed: the statistics are of this org's rows.

On main the planner drove the join from the records and re-read the person's edges once per record (4.6 million buffers for 2,000
records), and read the person's edges and records by their org alone (the index condition held no id).
The read is bounded by what the person has, not by the records of the org.

Needs a migrated database: PG_CORE_URL, PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import json
import re
import uuid

import pytest

from app.services.graph_db.postgres.entity_access import (
    _PERSON_ANY_ORDER_LISTED_SQL,
    _PERSON_ANY_ORDER_SQL,
)

from .test_departments_relink_plan import PARTITIONS, _admin
from .test_grants import in_org

pytestmark = pytest.mark.integration

RECORDS = 20_000
PEOPLE = 200
# 100 edges and 100 records of the first person, with their reads: under 300 buffers in every state. The driven-from-the-records plan read
# millions; a read of the person's records by org alone 50,000.
MAX_BUFFERS = 2_000


def _buffers(plan: dict) -> int:
    return int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))


def _scans(plan: dict) -> list[dict]:
    return ([plan] if "Relation Name" in plan else []) + [s for c in plan.get("Plans", []) for s in _scans(c)]


async def _load(pg_db, org: str, records: int, people: int) -> None:
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'records', 'r' || i,
            jsonb_build_object('orgId', $1::text, 'connectorId', 'app', 'isDeleted', false, 'indexingStatus', 'COMPLETED', 'recordType', 'FILE')
            FROM generate_series(0, $2::int - 1) i""", org, records), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'users', 'u' || i,
            jsonb_build_object('orgId', $1::text) FROM generate_series(0, $2::int - 1) i""", org, people), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'entityRelations', 'records', 'r' || i, 'users', 'u' || (i % $3::int), jsonb_build_object('edgeType', 'AUTHORED_BY')
            FROM generate_series(0, $2::int - 1) i""", org, records, people), write=True)


async def _erase(pg_db, org: str) -> None:
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.mark.pg_table_lock           # writes planner statistics of the shared tables
@pytest.mark.parametrize("sql", [_PERSON_ANY_ORDER_SQL, _PERSON_ANY_ORDER_LISTED_SQL], ids=["indexed", "listed"])
@pytest.mark.parametrize("state", ["no statistics", "other orgs", "analysed"])
async def test_the_read_is_bounded_by_the_persons_edges_not_the_orgs_records(pg_provider, pg_db, sql: str, state: str) -> None:
    org = uuid.uuid4().hex[:24]
    others = [uuid.uuid4().hex[:24] for _ in range(96)]
    try:
        if state == "other orgs":
            for other in others:               # every leaf holds a few rows of another org when it is analysed
                await _load(pg_db, other, 5, 2)
            await _admin("ANALYZE graph.nodes, graph.edges")
        await _load(pg_db, org, RECORDS, PEOPLE)
        if state == "no statistics":
            # As after a restore, before autovacuum analyses; other tests of the database, or autovacuum, may have analysed these tables.
            await _admin(f"DELETE FROM pg_statistic WHERE starelid IN ({PARTITIONS})")
        elif state == "analysed":
            await _admin("ANALYZE graph.nodes, graph.edges")

        async def explain(tx) -> dict:
            rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, org, org, ["app"], None, None, 10, ["u0"], ["AUTHORED_BY"], ["AUTHORED_BY"], [])
            return json.loads(rows[0][0])[0]["Plan"]

        with in_org(org):
            plan = await pg_db.run(explain)
        assert _buffers(plan) <= MAX_BUFFERS, f"{state}: {_buffers(plan)} buffers for a person with {RECORDS // PEOPLE} records among {RECORDS}"
        # The person's edges are read by the person's id, not by the org: the edge indexes are (org, id, type), and a read that only holds the org
        # reads every entity relation of the org per statement.
        for scan in _scans(plan):
            if scan["Relation Name"].startswith("edges"):
                assert re.search(r"\b(to_id|from_id)\b", scan.get("Index Cond", "")), (
                    f"{state}: {scan['Node Type']} on {scan['Relation Name']} reads the edges by org alone: {scan.get('Index Cond')!r}")
    finally:
        await _erase(pg_db, org)
        for other in others:
            await _erase(pg_db, other)
        await _admin("ANALYZE graph.nodes, graph.edges")
