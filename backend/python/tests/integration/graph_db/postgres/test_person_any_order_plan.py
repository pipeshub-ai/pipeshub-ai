"""A person's candidate records, in any order, are read from the person's edges and each record by its key.

The statement joins each entity-relation edge of the person to its record. On a store whose statistics have not caught up with a bulk
load (every row estimated at 1) the planner drove it from the records and re-read the person's edges once per record: 4.6 million
buffers for 2,000 records, 0.9 s, and quadratic after, so the broad-prefix lookup at 20,000 records ran past its deadline (503).
The read is bounded by what the person has, not by the records of the org, whatever the statistics say.

Needs a migrated database: PG_CORE_URL, PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import json
import uuid

import pytest

from app.services.graph_db.postgres.entity_access import (
    _PERSON_ANY_ORDER_LISTED_SQL,
    _PERSON_ANY_ORDER_SQL,
)

from .test_departments_relink_plan import PARTITIONS, _admin
from .test_grants import in_org

pytestmark = pytest.mark.integration

RECORDS = 4000
PEOPLE = 40
# 100 edges and 100 records of the first person, with their reads: a few hundred buffers. The driven-from-the-records plan read 5,000,000.
MAX_BUFFERS = 20_000


def _buffers(plan: dict) -> int:
    return int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))


@pytest.mark.pg_table_lock           # writes planner statistics of the shared tables
@pytest.mark.parametrize("sql", [_PERSON_ANY_ORDER_SQL, _PERSON_ANY_ORDER_LISTED_SQL], ids=["indexed", "listed"])
async def test_the_read_is_bounded_by_the_persons_edges_not_the_orgs_records(pg_provider, pg_db, sql: str) -> None:
    org = uuid.uuid4().hex[:24]
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'records', 'r' || i,
            jsonb_build_object('orgId', $1::text, 'connectorId', 'app', 'isDeleted', false, 'indexingStatus', 'COMPLETED', 'recordType', 'FILE')
            FROM generate_series(0, $2::int - 1) i""", org, RECORDS), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes SELECT $1, 'users', 'u' || i,
            jsonb_build_object('orgId', $1::text) FROM generate_series(0, $2::int - 1) i""", org, PEOPLE), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'entityRelations', 'records', 'r' || i, 'users', 'u' || (i % $3::int), jsonb_build_object('edgeType', 'AUTHORED_BY')
            FROM generate_series(0, $2::int - 1) i""", org, RECORDS, PEOPLE), write=True)
        try:
            # As after a restore or a bulk load, before autovacuum analyses: no column statistics (other tests of the database, or
            # autovacuum, may have analysed these tables). The rows are analysed again below.
            await _admin(f"DELETE FROM pg_statistic WHERE starelid IN ({PARTITIONS})")

            async def explain(tx) -> dict:
                rows = await tx.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, org, org, ["app"], None, None, 10, ["u0"], ["AUTHORED_BY"], ["AUTHORED_BY"], [])
                return json.loads(rows[0][0])[0]["Plan"]

            for state in ("no statistics", "analysed"):
                if state == "analysed":
                    await _admin("ANALYZE graph.nodes, graph.edges")
                plan = await pg_db.run(explain)
                assert _buffers(plan) <= MAX_BUFFERS, (
                    f"{state}: {_buffers(plan)} buffers for a person with {RECORDS // PEOPLE} records among {RECORDS}")
        finally:
            await _admin("ANALYZE graph.nodes, graph.edges")
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
