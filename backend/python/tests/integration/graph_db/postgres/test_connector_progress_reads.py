"""The reads behind a connector's sync progress and its link catch-up (graph_0051) answer for their own connector and organisation only, and cost
the rows they answer about, not every record of the organisation: row-level security keeps a plain statement from the connector's indexes.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_CORE_QUERY_URL (the query service's), PG_ADMIN_URL (to analyse),
PG_POOLER=none.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import asyncpg
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.postgres.lookups import STATS_REASONS

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration
RECORDS = CollectionNames.RECORDS.value
FOLDER = "text/directory"


def _doc(org: str, key: str, written: float, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"_key": key, "orgId": org, "connectorId": "c1", "recordName": key, "recordType": "FILE", "externalRecordId": key,
            "indexingStatus": "FAILED", "isDeleted": False, "updatedAtTimestamp": written, "lastIndexTimestamp": written, **fields}


@pytest.fixture
async def two_orgs(pg_db) -> tuple[OrgBound, OrgBound]:
    a, b = (OrgBound(StandInProvider(logging.getLogger("progress-reads"), pg_db), new_org()) for _ in range(2))
    await a.batch_upsert_nodes([
        _doc(a.org, "a1", 1000, reason="no text"), _doc(a.org, "a2", 1000, reason="no text"), _doc(a.org, "a3", 2000.5, reason="too large"),
        _doc(a.org, "a4", 2500.5, indexingStatus="COMPLETED"), _doc(a.org, "a5", 3000, indexingStatus="COMPLETED"),
        _doc(a.org, "folder", 3000, mimeType=FOLDER),
        _doc(a.org, "trashed", 3000, isDeleted=True, indexingStatus="COMPLETED"), _doc(a.org, "internal", 3000, isInternal=True), _doc(a.org, "stub", 3000, isPlaceholder=True),
        _doc(a.org, "elsewhere", 3000, connectorId="c2"),
    ], RECORDS)
    # The same connector id in another organisation.
    await b.batch_upsert_nodes([_doc(b.org, "b1", 9000, reason="other"), _doc(b.org, "b2", 9500, indexingStatus="COMPLETED")], RECORDS)
    return a, b


async def test_the_counts_are_of_the_connectors_live_files_in_its_own_organisation(two_orgs) -> None:
    a, b = two_orgs
    asked = ["FAILED", "COMPLETED", "QUEUED"]
    assert await a.count_connector_records_by_status("c1", asked) == {"FAILED": 3, "COMPLETED": 2}
    assert await b.count_connector_records_by_status("c1", asked) == {"FAILED": 1, "COMPLETED": 1}
    assert await b.count_connector_records_by_status("c2", asked) == {}

    async def reasons(p: OrgBound) -> list[tuple]:
        rows = await p._q(lambda tx: tx.fetch(STATS_REASONS, "c1", ["FAILED"], [FOLDER]), None)
        return [tuple(r) for r in rows]
    assert await reasons(a) == [("FAILED", "no text", 2), ("FAILED", "too large", 1)]
    assert await reasons(b) == [("FAILED", "other", 1)]


async def test_records_indexed_since_a_time_are_counted_in_their_own_organisation(two_orgs) -> None:
    a, b = two_orgs
    # Only what indexing finished with; a trashed record too, which this read has never left out.
    assert await a.count_records_indexed_since("c1", 0) == (3, 2500)
    assert await a.count_records_indexed_since("c1", 2500) == (3, 2500)
    assert await a.count_records_indexed_since("c1", 2501) == (2, 3000)
    assert await a.count_records_indexed_since("c1", 3000) == (0, None)
    assert await b.count_records_indexed_since("c1", 0) == (1, 9500)


async def test_catch_up_pages_meet_every_record_once_and_none_of_another_organisation(two_orgs) -> None:
    a, b = two_orgs
    seen, since, after = [], 0, ""
    while page := await a.link_catchup_page(a.org, "c1", since, after, 2):
        seen += [r["id"] for r in page]
        since, after = page[-1]["updatedAtTimestamp"], page[-1]["id"]
        assert len(seen) <= 9, seen
    assert seen == ["a1", "a2", "a3", "a4", "a5", "folder", "internal", "stub", "trashed"]
    assert [r["id"] for r in await b.link_catchup_page(b.org, "c1", 0, "", 100)] == ["b1", "b2"]
    # Naming another organisation answers nothing of it.
    assert await b.link_catchup_page(a.org, "c1", 0, "", 100) == []


async def test_arguments_the_vetted_reads_refuse_are_answered_by_the_plain_statements(pg_db) -> None:
    """A page that ends at a record whose id is over 200 characters is followed by the next one, and an over-long connector id is counted."""
    p = OrgBound(StandInProvider(logging.getLogger("progress-reads"), pg_db), new_org())
    long_id, connector = "b" * 201, "c" * 201
    await p.batch_upsert_nodes([_doc(p.org, "a", 1000), _doc(p.org, long_id, 1000), _doc(p.org, "c", 1000), _doc(p.org, "d", 2000),
                                _doc(p.org, "e", 3000, connectorId=connector, indexingStatus="COMPLETED")], RECORDS)
    assert [r["id"] for r in await p.link_catchup_page(p.org, "c1", 0, "", 2)] == ["a", long_id]
    assert [r["id"] for r in await p.link_catchup_page(p.org, "c1", 1000, long_id, 2)] == ["c", "d"]
    assert [r["id"] for r in await p.link_catchup_page(p.org, "c1", 0, "", 1001)] == ["a", long_id, "c", "d"]
    assert [r["id"] for r in await p.link_catchup_page(p.org, connector, 0, "", 2)] == ["e"]
    assert await p.count_connector_records_by_status(connector, ["COMPLETED"]) == {"COMPLETED": 1}
    assert await p.count_connector_records_by_status("c1", ["FAILED", *(f"S{i}" for i in range(64))]) == {"FAILED": 4}
    assert await p.count_records_indexed_since(connector, 0) == (1, 3000)
    assert await p.count_connector_records_by_status("", ["FAILED"]) == {}
    assert (await p.get_connector_stats(p.org, connector))["success"] is True


async def test_no_organisation_answers_nothing_and_the_catch_up_read_is_the_connectors_service_only(two_orgs) -> None:
    calls = ("SELECT * FROM graph.records_written_since('c1', 0)",
             "SELECT * FROM graph.records_count_by_status('c1', ARRAY['FAILED'], ARRAY[]::text[])",
             "SELECT * FROM graph.records_indexed_since('c1', ARRAY['COMPLETED'], 0)")
    con = await asyncpg.connect(os.environ["PG_CORE_URL"])
    try:
        await con.execute("SET ROLE pipeshub_connectors")
        for org, some in ((two_orgs[0].org, True), ("", False)):
            await con.execute("SELECT set_config('app.org_id', $1, false)", org)
            assert [bool(await con.fetch(call)) for call in calls] == [some] * 3, org
    finally:
        await con.close()
    con = await asyncpg.connect(os.environ["PG_CORE_QUERY_URL"])
    try:
        await con.execute("SET ROLE pipeshub_query")
        await con.execute("SELECT set_config('app.org_id', $1, false)", two_orgs[0].org)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await con.fetch(calls[0])
        assert [bool(await con.fetch(call)) for call in calls[1:]] == [True, True]
    finally:
        await con.close()


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
async def test_the_reads_cost_what_they_answer_about_not_the_organisation(pg_db) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("progress-reads"), pg_db), new_org())
    await p._q(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
        SELECT $1, 'records', 'r' || lpad(i::text, 6, '0'), jsonb_build_object('orgId', $1::text, 'connectorId', CASE WHEN i % 200 = 0 THEN 'small' ELSE 'big' END,
            'indexingStatus', 'FAILED', 'isDeleted', false, 'updatedAtTimestamp', i, 'lastIndexTimestamp', i, 'recordName', repeat('x', 200))
        FROM generate_series(1, 20000) i""", p.org), None, write=True)
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute("ANALYZE graph.nodes")
    finally:
        await admin.close()

    async def pages(call: str) -> int:
        async def second_run(tx: Any) -> list:  # noqa: ANN401
            await tx.fetch(call)      # the connection's first call also reads the catalog
            return await tx.fetch(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {call}")
        plan = json.loads((await p._q(second_run, None))[0][0])[0]["Plan"]
        return plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
    whole = await pages(f"SELECT count(*) FROM graph.nodes WHERE org_id = '{p.org}' AND coll = 'records' AND doc->>'connectorId' = 'small'")
    for call in ("SELECT * FROM graph.records_written_since('big', 10000, '', 50)",
                 "SELECT * FROM graph.records_count_by_status('small', ARRAY['FAILED'], ARRAY[]::text[])",
                 "SELECT * FROM graph.records_indexed_since('small', ARRAY['FAILED'], 0)"):
        cost = await pages(call)
        assert cost < whole / 3, (call, cost, whole)
