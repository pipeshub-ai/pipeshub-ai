"""The access sample of a record group on PostgreSQL: a few ids of one record type, read by seeking the group's edges and stopping at the limit.

The code repository list checks each repo with this sample. It used to build the whole group (every member, its type, its hierarchy) before taking five,
which took past the statement timeout on a repository of tens of thousands of files.
Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import os

import asyncpg
import pytest

from tests.support import plan_gate

from .pg_support import OrgBound, StandInProvider, new_org
from .test_code_hop_paging import _admin
from .test_connector_stats_counts import NO_GRAPH_STATS, RESTORE_GRAPH

pytestmark = pytest.mark.integration

GROUP_SIZE = 20_000
FOREIGN_PER_ORG = 2_000   # edges of each of ten other orgs that share this org's hash leaf


async def _admin_value(sql: str, *args: object) -> object:
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return await con.fetchval(sql, *args)
    finally:
        await con.close()


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
@pytest.mark.parametrize("stats", ["fresh", "older-than-the-org", "analysed"])
async def test_a_large_groups_sample_stops_at_its_limit(pg_db, stats: str) -> None:
    """The sample costs its limit on an org just loaded too: with no statistics (fresh), or ones taken before the org's rows came, as well as once they are analysed."""
    try:
        await _sample_of_a_large_group(pg_db, stats)
    finally:
        await _admin(RESTORE_GRAPH)


async def _sample_of_a_large_group(pg_db, stats: str) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sample"), pg_db), new_org())
    if stats == "older-than-the-org":
        await _admin(RESTORE_GRAPH)
    await p._lrows("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'records', 'f-' || lpad(i::text, 5, '0'), jsonb_build_object('orgId', $1::text,
        'connectorId', CASE WHEN i % 13 = 0 THEN 'conn-other' ELSE 'conn-code' END, 'recordType', CASE WHEN i % 3 = 0 THEN 'FILE' ELSE 'CODE_FILE' END,
        'isDeleted', i % 5 = 0) FROM generate_series(1, $2) i""", p.org, GROUP_SIZE, write=True)
    await p._lrows("""INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'recordGroups', 'g-code', jsonb_build_object('orgId', $1::text))""", p.org, write=True)
    # Other orgs' edges in this org's hash leaf of graph.edges_def, written first, as CI's shared database has them: a scan of the leaf
    # passes over them before it reaches this org's rows.
    foreign = await _admin_value("""WITH w AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id)
        SELECT o.id, 'belongsTo', 'records', 'x-' || i, 'recordGroups', 'g-code' FROM (
          SELECT c.id FROM generate_series(1, 2000) n CROSS JOIN LATERAL (SELECT substr(md5($1 || n), 1, 24) AS id) c
          WHERE c.id <> $1 AND EXISTS (SELECT 1 FROM generate_series(0, 15) r
            WHERE satisfies_hash_partition('graph.edges_def'::regclass, 16, r, $1::text) AND satisfies_hash_partition('graph.edges_def'::regclass, 16, r, c.id))
          LIMIT 10) o CROSS JOIN generate_series(1, $2) i RETURNING tableoid) SELECT ARRAY[count(*), count(DISTINCT tableoid), min(tableoid::oid)::bigint] FROM w""",
        p.org, FOREIGN_PER_ORG)
    await p.batch_create_edges([{"from_id": f"f-{i:05d}", "from_collection": "records", "to_id": "g-code", "to_collection": "recordGroups"}
                                for i in range(1, GROUP_SIZE + 1)], "belongsTo")
    leaf = await _admin_value("SELECT tableoid::oid::bigint FROM graph.edges WHERE org_id = $1 AND to_id = 'g-code' LIMIT 1", p.org)
    assert foreign == [10 * FOREIGN_PER_ORG, 1, leaf], f"the other orgs' edges are not all in this org's leaf: {foreign}, leaf {leaf}"
    # The rest of the org, filed elsewhere: the group is a small part of the org's edges, as on a real install.
    await p._lrows("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) SELECT $1, 'belongsTo', 'records', 'n-' || i, 'recordGroups',
        'g-' || (i % 50) FROM generate_series(1, $2) i""", p.org, 10 * GROUP_SIZE, write=True)

    if stats != "older-than-the-org":
        await _admin(RESTORE_GRAPH if stats == "analysed" else NO_GRAPH_STATS)
    ids = await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "CODE_FILE", 5)

    assert len(ids) == 5 and len(set(ids)) == 5
    for rid in ids:
        i = int(rid.removeprefix("f-"))
        assert i % 13 and i % 3 and i % 5, f"{rid} is another connector's, another type or deleted"
    assert await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "MAIL", 5) == []
    assert await p.sample_record_ids_in_group("g-none", "conn-code", p.org, "CODE_FILE", 5) == []

    send, plans = p._p._lrows, []

    async def explained(sql: str, *args: object, **kw: object) -> list:      # the statement as the provider sends it: its text, its arguments, its settings
        (row,) = await send("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args, **kw)
        plans.append(plan_gate.root(row[0]))
        return []
    p._p._lrows = explained
    await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "CODE_FILE", 5)
    (plan,) = plans
    # Rows each scan handed up (per loop, times its loops), not the rows it passed over: a scan of a shared hash leaf skips other orgs'
    # rows (Rows Removed by Filter) however many there are, and that says nothing about this query. A plan that built the group before its
    # limit hands up the group's 20,000 edges.
    emitted = {rel: sum(n.get("Actual Rows", 0) * n.get("Actual Loops", 1) for n in plan_gate.scans(plan, rel)) for rel in ("edges", "nodes")}
    assert emitted["edges"] < 200 and emitted["nodes"] < 200, f"the read stops near the limit, not at the group's {GROUP_SIZE} edges: {emitted}"
    # and a record is read by its own id: any other index of the org hands up one row too, after passing over the org's
    passed = sum(n.get("Rows Removed by Filter", 0) * n.get("Actual Loops", 1) for n in plan_gate.scans(plan, "nodes"))
    assert passed < 200, f"the records of the sample were not read by their ids: {passed} other rows passed over"


async def test_a_failed_sample_raises_instead_of_answering_nothing(pg_db, monkeypatch) -> None:
    """An empty answer would hide the repository from the list: the failure goes to the caller, which answers 503."""
    p = OrgBound(StandInProvider(logging.getLogger("sample"), pg_db), new_org())

    async def down(*_a: object, **_k: object) -> list:
        raise ConnectionError("database went away")

    monkeypatch.setattr(p._p, "_lrows", down)
    with pytest.raises(ConnectionError):
        await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "CODE_FILE", 5)

