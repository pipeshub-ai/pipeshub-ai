"""``count_nodes_by_filters`` of a record group's records by status (the owed-work count of a connector sync) reads by index on PostgreSQL.

Under row-level security a plain statement cannot use an expression index on ``doc->>'recordGroupId'``: the generic count reads the whole org. The count by
group (and status) goes through the vetted function ``graph.records_count_by_group`` (graph_0024), which reads ``graph.nodes_record_group_status``. Needs a
migrated database (PG_CORE_URL, PG_ADMIN_URL).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import asyncpg
import pytest
import yaml

from app.services.graph_db.postgres.codegraph import _records_by_group
from tests.support import plan_gate

from .pg_support import new_org
from .test_grants import in_org
from .test_kg_read import _admin

pytestmark = [pytest.mark.integration, pytest.mark.pg_table_lock]       # ANALYZE writes the shared planner statistics

INDEX = "nodes_record_group_status"
GROUPS, PER_GROUP, TARGET = 40, 2500, "g7"
OPEN = ["NOT_STARTED", "QUEUED", "IN_PROGRESS"]
MANIFEST = Path(__file__).resolve().parents[5] / "db" / "versions" / "graph" / "vetted" / "manifest.yaml"
GENERIC = """SELECT count(*) FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records'
    AND NOT EXISTS (SELECT 1 FROM unnest($2::text[], $3::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
    AND NOT EXISTS (SELECT 1 FROM jsonb_each($4::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key))"""


async def _seed(pg_db, org: str) -> None:
    with in_org(org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'records', 'r' || g || '-' || n, jsonb_build_object('orgId', $1::text, 'recordGroupId', 'g' || g,
                'indexingStatus', CASE n % 5 WHEN 0 THEN 'COMPLETED' WHEN 1 THEN 'QUEUED' WHEN 2 THEN 'NOT_STARTED' WHEN 3 THEN 'IN_PROGRESS' ELSE 'FAILED' END)
            FROM generate_series(1, $2) g, generate_series(1, $3) n""", org, GROUPS, PER_GROUP), write=True)
    await _admin("ANALYZE graph.nodes")


def _body() -> str:
    """The query of the vetted function, as the manifest has it, with the parameters of one call written in."""
    entry = next(f for f in yaml.safe_load(MANIFEST.read_text())["functions"] if f["name"] == "graph.records_count_by_group")
    return "SELECT " + entry["body"].replace("RETURN (SELECT ", "").strip().rstrip(";").removesuffix(")")


async def _owner_plan(org: str, statuses: str | None) -> list:
    """EXPLAIN of the function's own query as a role that is not under row-level security (the function's owner reads that way)."""
    sql = _body()
    for name, value in (("v_org", f"'{org}'"), ("p_group_id", f"'{TARGET}'"), ("p_statuses", f"ARRAY[{statuses}]::text[]" if statuses else "NULL::text[]"), ("p_stamp", f"'{org}'")):
        sql = re.sub(rf"\b{name}\b", value, sql)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
    finally:
        await con.close()


async def test_the_count_of_a_groups_open_records_is_exact(pg_db, pg_provider) -> None:
    org = new_org()
    await _seed(pg_db, org)
    filters, in_filters = {"orgId": org, "recordGroupId": TARGET}, {"indexingStatus": OPEN}
    with in_org(org):
        assert await pg_provider.count_nodes_by_filters("records", filters, in_filters) == 3 * PER_GROUP // 5
        assert await pg_provider.count_nodes_by_filters("records", {"recordGroupId": TARGET}) == PER_GROUP
        assert await pg_provider.count_nodes_by_filters("records", {"recordGroupId": "none"}, in_filters) == 0
        assert await pg_provider.count_nodes_by_filters("records", filters, {"indexingStatus": []}) == 0
        assert await pg_provider.count_nodes_by_filters("records", {**filters, "orgId": "someone-else"}, in_filters) == 0     # the doc's own orgId is still compared
        # the generic statement counts what the function does, for each shape it takes over
        for f, i in ((filters, in_filters), ({"recordGroupId": TARGET}, None), ({"recordGroupId": TARGET}, {"indexingStatus": ["FAILED", "COMPLETED"]})):
            assert await pg_provider.count_nodes_by_filters("records", f, i) == await _generic(pg_db, org, f, i), (f, i)


async def _generic(pg_db, org: str, f: dict, i: dict | None) -> int:
    keys = list(f)
    vals = [json.dumps(f[k]) for k in keys]
    ins = json.dumps({k: list(v) for k, v in (i or {}).items()})
    return await pg_db.run(lambda tx: tx.fetchval(GENERIC, org, keys, vals, ins), custom_plan=True)


async def test_the_function_reads_the_group_by_the_index_where_the_generic_statement_reads_the_org(pg_db) -> None:
    org = new_org()
    await _seed(pg_db, org)
    plan = await _owner_plan(org, "'NOT_STARTED','QUEUED','IN_PROGRESS'")
    reads = plan_gate.scans(plan, "nodes")
    assert reads and not plan_gate.unkeyed(plan, "nodes", r"recordGroupId", r".*" + INDEX), plan_gate.unkeyed(plan, "nodes", r"recordGroupId", r".*" + INDEX)
    assert not any(r["Node Type"] == "Seq Scan" for r in reads)
    assert not plan_gate.unkeyed(await _owner_plan(org, None), "nodes", r"recordGroupId", r".*" + INDEX)       # no status filter: the group alone bounds it

    async def touched(sql: str, *args: object) -> int:
        async def go(tx) -> list:
            await tx._con.fetch(sql, *args)          # once to compile the function and warm the catalog caches: only the read is measured
            return await tx._con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)
        with in_org(org):
            top = plan_gate.root(await pg_db.run(go, custom_plan=True))
        return top["Shared Hit Blocks"] + top["Shared Read Blocks"]

    count = "SELECT graph.records_count_by_group($1, $2)"
    call = await touched(count, "none", OPEN)          # what a call reads for a group with no records: about 50 pages, not part of the group
    keyed = await touched(count, TARGET, OPEN) - call
    generic = await touched(GENERIC, org, ["recordGroupId"], [f'"{TARGET}"'], '{"indexingStatus": ["NOT_STARTED", "QUEUED", "IN_PROGRESS"]}')
    # The generic statement reads the org's 100k records; the function reads one group of GROUPS, its pages once per status: GROUPS / len(OPEN), 13 times less.
    assert call * 10 < generic, (call, generic)          # a function that read the org would read it for an empty group too
    assert keyed * 10 < generic, (keyed, call, generic)


async def test_the_existence_check_answers_the_count_and_stops_at_the_first_entry(pg_db, pg_provider) -> None:
    """``has_nodes_by_filters`` goes to ``graph.records_exist_by_group`` (graph_0046): the indexing handler asks it once per finished file, and a count there
    read the group's whole backlog each time (about N^2/2 index entries over a first index of N files)."""
    org = new_org()
    await _seed(pg_db, org)
    filters, in_filters = {"orgId": org, "recordGroupId": TARGET}, {"indexingStatus": OPEN}
    with in_org(org):
        for f, i in ((filters, in_filters), ({"recordGroupId": TARGET}, None), ({"recordGroupId": "none"}, in_filters), (filters, {"indexingStatus": []}),
                     ({**filters, "orgId": "someone-else"}, in_filters), (filters, {"indexingStatus": ["NO_SUCH_STATUS"]})):
            assert await pg_provider.has_nodes_by_filters("records", f, i) is (await pg_provider.count_nodes_by_filters("records", f, i) > 0), (f, i)
    with in_org(new_org()):
        assert await pg_provider.has_nodes_by_filters("records", {"recordGroupId": TARGET}, in_filters) is False       # another org's records

    async def touched(sql: str, *args: object) -> int:
        async def go(tx) -> list:
            await tx._con.fetch(sql, *args)
            return await tx._con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)
        with in_org(org):
            top = plan_gate.root(await pg_db.run(go, custom_plan=True))
        return top["Shared Hit Blocks"] + top["Shared Read Blocks"]

    exists = await touched("SELECT graph.records_exist_by_group($1, $2)", TARGET, OPEN)
    count = await touched("SELECT graph.records_count_by_group($1, $2)", TARGET, OPEN)
    assert exists * 3 < count, (exists, count)          # the count reads the group's 1,500 open entries; the existence check, the first


@pytest.mark.parametrize(("collection", "filters", "in_filters", "expected"), [
    ("records", {"recordGroupId": "g", "orgId": "o"}, {"indexingStatus": ["A", "B"]}, ("g", ["A", "B"], "o")),
    ("records", {"recordGroupId": "g"}, None, ("g", None, None)),
    ("records", {"recordGroupId": "g"}, {"indexingStatus": []}, ("g", [], None)),
    ("records", {"recordGroupId": 7}, None, None),                                   # not a string
    ("records", {"recordGroupId": "g", "isDeleted": False}, None, None),            # another key: the generic statement
    ("records", {"recordGroupId": "g"}, {"indexingStatus": [1]}, None),
    ("records", {"recordGroupId": "g"}, {"mimeType": ["x"]}, None),
    ("blocks", {"recordGroupId": "g"}, None, None),
    ("records", None, None, None),
    ("records", {"recordGroupId": "g" * 201}, None, None),
])
def test_only_the_count_the_function_answers_goes_to_it(collection, filters, in_filters, expected) -> None:
    assert _records_by_group(collection, filters, in_filters) == expected


async def test_the_provider_asks_the_function_for_the_group_count_and_the_generic_statement_for_the_rest(pg_db, pg_provider) -> None:
    from app.core.db import catalog

    org = new_org()
    with in_org(org), catalog.recording() as seen:
        await pg_provider.count_nodes_by_filters("records", {"orgId": org, "recordGroupId": TARGET}, {"indexingStatus": OPEN})
        await pg_provider.count_nodes_by_filters("records", {"recordGroupId": TARGET, "isDeleted": False})
        await pg_provider.count_nodes_by_filters("blocks", {"recordGroupId": TARGET})
    tags = [e.tag for e in seen.values()]
    assert "graph.records_count_by_group" in tags and "graph.count_nodes_by_filters" in tags
