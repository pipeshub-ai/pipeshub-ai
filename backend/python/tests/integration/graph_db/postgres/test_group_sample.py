"""The access sample of a record group on PostgreSQL: a few ids of one record type, read by seeking the group's edges and stopping at the limit.

The code repository list checks each repo with this sample. It used to build the whole group (every member, its type, its hierarchy) before taking five,
which took past the statement timeout on a repository of tens of thousands of files.
Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import inspect
import logging
import re
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.postgres.lookups import LookupsMixin
from tests.support import plan_gate

from .pg_support import OrgBound, StandInProvider, new_org
from .test_code_hop_paging import _admin

if TYPE_CHECKING:
    from app.core.db.uow import Tx

pytestmark = pytest.mark.integration

GROUP_SIZE = 20_000
# The statement as the provider sends it, read from the provider's source, so the plan below is the one it runs.
SAMPLE_SQL = re.search(r'sql = """(/\* pipeshub:graph.sample_record_ids_in_group \*/.*?)"""', inspect.getsource(LookupsMixin.sample_record_ids_in_group),
                       re.S).group(1)


@pytest.mark.parametrize("stats", ["fresh", pytest.param("analysed", marks=pytest.mark.pg_table_lock)])   # analysed changes the planner statistics of shared tables
async def test_a_large_groups_sample_stops_at_its_limit(pg_db, stats: str) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sample"), pg_db), new_org())
    await p._lrows("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'records', 'f-' || lpad(i::text, 5, '0'), jsonb_build_object('orgId', $1::text,
        'connectorId', CASE WHEN i % 13 = 0 THEN 'conn-other' ELSE 'conn-code' END, 'recordType', CASE WHEN i % 3 = 0 THEN 'FILE' ELSE 'CODE_FILE' END,
        'isDeleted', i % 5 = 0) FROM generate_series(1, $2) i""", p.org, GROUP_SIZE, write=True)
    await p._lrows("""INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'recordGroups', 'g-code', jsonb_build_object('orgId', $1::text))""", p.org, write=True)
    await p.batch_create_edges([{"from_id": f"f-{i:05d}", "from_collection": "records", "to_id": "g-code", "to_collection": "recordGroups"}
                                for i in range(1, GROUP_SIZE + 1)], "belongsTo")
    # The rest of the org, filed elsewhere: the group is a small part of the org's edges, as on a real install.
    await p._lrows("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) SELECT $1, 'belongsTo', 'records', 'n-' || i, 'recordGroups',
        'g-' || (i % 50) FROM generate_series(1, $2) i""", p.org, 10 * GROUP_SIZE, write=True)

    if stats == "analysed":
        await _admin("ANALYZE graph.edges")
        await _admin("ANALYZE graph.nodes")
    ids = await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "CODE_FILE", 5)

    assert len(ids) == 5 and len(set(ids)) == 5
    for rid in ids:
        i = int(rid.removeprefix("f-"))
        assert i % 13 and i % 3 and i % 5, f"{rid} is another connector's, another type or deleted"
    assert await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "MAIL", 5) == []
    assert await p.sample_record_ids_in_group("g-none", "conn-code", p.org, "CODE_FILE", 5) == []

    if stats == "fresh":
        # With no statistics at all the planner may read the org's records through another index for each edge; a table that autovacuum has
        # analysed, as every running install's is, plans the seek below.
        return

    async def explain(tx: Tx) -> str:
        return await tx._con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + SAMPLE_SQL, p.org, "g-code", "conn-code", p.org, "CODE_FILE", 5)
    plan = plan_gate.root(await p._q(explain, None))
    read = {rel: sum((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1) for n in plan_gate.scans(plan, rel))
            for rel in ("edges", "nodes")}
    # The planner may scan the org's edge partition rather than seek the group (other orgs' rows can share it), reading rows until it has
    # the limit: a few hundred rows here, against the group's 20,000 that the old listing built before its limit.
    bound = GROUP_SIZE // 10
    assert read["edges"] < bound and read["nodes"] < bound, f"the read stops near the limit, not at the group's {GROUP_SIZE} edges: {read}"

async def test_a_failed_sample_raises_instead_of_answering_nothing(pg_db, monkeypatch) -> None:
    """An empty answer would hide the repository from the list: the failure goes to the caller, which answers 503."""
    p = OrgBound(StandInProvider(logging.getLogger("sample"), pg_db), new_org())

    async def down(*_a: object, **_k: object) -> list:
        raise ConnectionError("database went away")

    monkeypatch.setattr(p._p, "_lrows", down)
    with pytest.raises(ConnectionError):
        await p.sample_record_ids_in_group("g-code", "conn-code", p.org, "CODE_FILE", 5)

