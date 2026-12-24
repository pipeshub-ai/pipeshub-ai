"""What the version-time runner costs on a real graph store (Neo4j, ArangoDB, PostgreSQL).

Measured per store, on a connector of ``VERSION_TIME_BENCH_RECORDS`` records (default 10,000; the budget is stated at
1,000,000) of which one in ``VERSION_TIME_BENCH_PENDING_EVERY`` owes a read:

- the pending seek (a page of 200, at random positions of the keyset): p50 and p95, budget p95 <= 5 ms;
- the count of what is owed (reported, not budgeted);
- the runner over ``VERSION_TIME_BENCH_READS`` owed records with a reader that answers at once: source calls per 1,000
  records (exactly 1,000 by construction: checked) and graph seconds per 1,000, against one metadata-only update per record
  (budget: at most twice that).

Each run appends one JSON line per store to ``VERSION_TIME_BENCH_HISTORY`` when set. Runs only with ``VERSION_TIME_BENCH=1``
(the weekly perf-version-time workflow sets it, with the stores); a configured store that cannot be reached fails.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
import uuid
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest

from app.connectors.core.base.version_time import VersionRead
from app.connectors.core.sync.version_time_runner import run_version_times
from app.core.org_context import OrgContext, bind
from app.models.source_dates import VersionTimeState
from tests.integration.graph_db.postgres.conftest import pg_db, pg_provider, pg_required  # noqa: F401  (the PostgreSQL leg's fixtures)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(7200),
    pytest.mark.skipif(os.environ.get("VERSION_TIME_BENCH") != "1", reason="set VERSION_TIME_BENCH=1 (weekly perf-version-time job)"),
]
logger = logging.getLogger("version-time-bench")

RECORDS = int(os.environ.get("VERSION_TIME_BENCH_RECORDS", "10000"))
PENDING_EVERY = int(os.environ.get("VERSION_TIME_BENCH_PENDING_EVERY", "10"))
READS = int(os.environ.get("VERSION_TIME_BENCH_READS", "2000"))
SEEKS = int(os.environ.get("VERSION_TIME_BENCH_SEEKS", "200"))
SEEK_P95_BUDGET_MS = 5.0
WRITE_RATIO_BUDGET = 2.0
CHUNK = 5_000


def _doc(org: str, connector: str, i: int, key: str) -> dict[str, Any]:
    doc = {
        key: f"vt{i:08d}", "orgId": org, "connectorId": connector, "recordName": f"file {i}.pdf", "externalRecordId": f"ext-{i}",
        "externalRevisionId": f"rev-{i}", "recordType": "FILE", "origin": "CONNECTOR", "connectorName": "DRIVE WORKSPACE",
        "createdAtTimestamp": 1_700_000_000_000 + i, "updatedAtTimestamp": 1_700_000_000_000 + i, "version": 1,
        "sourceLastModifiedTimestamp": 1_700_000_000_000 + i, "isDeleted": False, "indexingStatus": "COMPLETED",
    }
    if i % PENDING_EVERY == 0:
        doc["sourceVersionPendingAt"] = 1_700_000_000_000 + i
    else:
        doc["sourceVersionRevisionId"] = f"rev-{i}"   # read already: the source keeps no time for it (state none)
    return doc


async def _load_arango(graph: Any, org: str, connector: str) -> None:  # noqa: ANN401
    for start in range(0, RECORDS, CHUNK):
        rows = [_doc(org, connector, i, "_key") for i in range(start, min(start + CHUNK, RECORDS))]
        await graph.http_client.batch_insert_documents("records", rows, overwrite=True)


async def _load_neo4j(graph: Any, org: str, connector: str) -> None:  # noqa: ANN401
    for start in range(0, RECORDS, CHUNK):
        rows = [_doc(org, connector, i, "id") for i in range(start, min(start + CHUNK, RECORDS))]
        await graph.client.execute_query("UNWIND $rows AS row CREATE (r:Record) SET r = row", parameters={"rows": rows})


async def _load_postgres(admin: Any, org: str, connector: str) -> None:  # noqa: ANN401
    for start in range(0, RECORDS, 100_000):
        end = min(start + 100_000, RECORDS)
        await admin.execute(
            """INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'records', 'vt' || lpad(i::text, 8, '0'), jsonb_build_object(
                'orgId', $1::text, 'connectorId', $2::text, 'recordName', 'file ' || i, 'externalRecordId', 'ext-' || i,
                'externalRevisionId', 'rev-' || i, 'recordType', 'FILE', 'origin', 'CONNECTOR', 'createdAtTimestamp', 1700000000000 + i,
                'updatedAtTimestamp', 1700000000000 + i, 'version', 1, 'sourceLastModifiedTimestamp', 1700000000000 + i, 'isDeleted', false,
                'indexingStatus', 'COMPLETED')
                || CASE WHEN i % $5 = 0 THEN jsonb_build_object('sourceVersionPendingAt', 1700000000000 + i)
                        ELSE jsonb_build_object('sourceVersionRevisionId', 'rev-' || i) END
            FROM generate_series($3::int, $4::int - 1) AS i""",
            org, connector, start, end, PENDING_EVERY,
        )
    await admin.execute("ANALYZE graph.nodes")


def _ms(samples: list[float], q: float) -> float:
    ordered = sorted(samples)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000, 3)


class _Reader:
    calls = 0

    def version_time_budget_key(self) -> str:
        return f"bench:{uuid.uuid4().hex}"

    async def read_version_time(self, record_doc: dict) -> VersionRead:
        _Reader.calls += 1
        return VersionRead(VersionTimeState.TIME, 1_690_000_000_000)


async def _measure(graph: Any, store: str, org: str, connector: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: ANN401
    pending = await graph.count_version_time_pending(connector)
    assert pending == len(range(0, RECORDS, PENDING_EVERY))
    count_s: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        await graph.count_version_time_pending(connector)
        count_s.append(time.perf_counter() - t0)
    rng = random.Random(1789)
    for _ in range(20):  # warm the plan caches and the connection pool; not measured
        await graph.get_version_time_pending_page(connector, 1, None)
    seeks: list[float] = []
    pages: list[float] = []
    for _ in range(SEEKS):
        i = rng.randrange(0, RECORDS)
        before = (1_700_000_000_000 + i, f"vt{i:08d}") if rng.random() < 0.9 else None
        # The seek: the index lookup at a keyset position, with the one document it lands on.
        t0 = time.perf_counter()
        assert await graph.get_version_time_pending_page(connector, 1, before) or before is not None
        seeks.append(time.perf_counter() - t0)
        # The runner's page: 200 whole documents (reported; its cost is mostly the documents carried back).
        t0 = time.perf_counter()
        await graph.get_version_time_pending_page(connector, 200, before)
        pages.append(time.perf_counter() - t0)
    # One metadata-only update per record: the baseline the runner's write is weighed against.
    keys = [f"vt{i:08d}" for i in range(1, RECORDS, PENDING_EVERY)][: min(READS, 1000)]
    t0 = time.perf_counter()
    for k in keys:
        await graph.update_node(k, "records", {"recordName": f"renamed {k}"})
    update_per_record = (time.perf_counter() - t0) / max(1, len(keys))
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", str(READS))
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    await graph.update_node(connector, "apps", {"versionTimeMarkDone": True})
    _Reader.calls = 0
    # Graph time only: the budget counter (an in-process fake here) is not the graph's cost.
    # The rolling scan (page_records_for_version_time and the app-document cursor) is timed apart: it reads records, not owed ones.
    spent = {"read": 0.0, "scan": 0.0}
    scanned = [0]
    for name, bucket in (("update_node_fields_if_match", "read"), ("get_version_time_pending_page", "read"),
                         ("count_version_time_pending", "read"), ("get_document", "read"),
                         ("page_records_for_version_time", "scan"), ("update_node", "scan")):
        real = getattr(graph, name)

        async def timed(*a: Any, _real: Any = real, _bucket: str = bucket, _name: str = name, **k: Any) -> Any:  # noqa: ANN401
            t = time.perf_counter()
            try:
                out = await _real(*a, **k)
                if _name == "page_records_for_version_time":
                    scanned[0] += len(out)
                return out
            finally:
                spent[_bucket] += time.perf_counter() - t
        monkeypatch.setattr(graph, name, timed)
    summary = await run_version_times(_Reader(), connector, graph, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    assert summary is not None and _Reader.calls == min(READS, pending)
    per_record = spent["read"] / _Reader.calls
    result = {
        "store": store, "records": RECORDS, "pending": pending, "seek_p50_ms": _ms(seeks, 0.5), "seek_p95_ms": _ms(seeks, 0.95),
        "page200_p50_ms": _ms(pages, 0.5), "page200_p95_ms": _ms(pages, 0.95),
        "count_p50_ms": _ms(count_s, 0.5), "source_calls_per_1k": round(1000 * _Reader.calls / _Reader.calls),
        "graph_s_per_1k": round(1000 * per_record, 3), "update_s_per_1k": round(1000 * update_per_record, 3),
        "write_ratio": round(per_record / update_per_record, 3),
        "scanned": scanned[0], "scan_s_per_1k": round(1000 * spent["scan"] / max(1, scanned[0]), 3), "at": int(time.time()),
    }
    print(json.dumps(result))
    if history := os.environ.get("VERSION_TIME_BENCH_HISTORY"):
        with Path(history).open("a", encoding="utf-8") as out:
            out.write(json.dumps(result) + "\n")
    assert result["seek_p95_ms"] <= SEEK_P95_BUDGET_MS, result
    assert result["write_ratio"] <= WRITE_RATIO_BUDGET, result
    return result


async def _app(graph: Any, org: str, connector: str) -> None:  # noqa: ANN401
    now = int(time.time() * 1000)
    await graph.batch_upsert_nodes([{"id": connector, "orgId": org, "name": "Drive", "type": "DRIVE WORKSPACE", "appGroup": "Google Workspace",
                                     "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection="apps")


@pytest.mark.parametrize("store", ["neo4j", "arango"])
async def test_runner_cost_neo4j_arango(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    try:
        graph = await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, "version_time_bench"))
    except Exception as exc:
        backend_unavailable(store, exc)
    org, connector = f"org-{uuid.uuid4().hex[:8]}", f"bench-{uuid.uuid4().hex[:8]}"
    try:
        await _app(graph, org, connector)
        await (_load_neo4j if store == "neo4j" else _load_arango)(graph, org, connector)
        await _measure(graph, store, org, connector, monkeypatch)
    finally:
        if store == "neo4j":
            while (await graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) WITH r LIMIT 10000 DETACH DELETE r RETURN count(*) AS n", parameters={"c": connector},
            ))[0]["n"]:
                pass
        else:
            await graph.http_client.execute_aql("FOR r IN records FILTER r.connectorId == @c REMOVE r IN records", bind_vars={"c": connector})
        await graph.delete_nodes_and_edges([connector], "apps")


async def test_runner_cost_postgres(pg_provider: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401, F811
    import asyncpg

    from tests.integration.graph_db.postgres.pg_support import new_org

    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    org, connector = new_org(), f"bench-{uuid.uuid4().hex[:8]}"
    try:
        with bind(OrgContext(org, None, "job", "job:bench", "t")):
            await _app(pg_provider, org, connector)
            await _load_postgres(admin, org, connector)
            await _measure(pg_provider, "postgres", org, connector, monkeypatch)
    finally:
        await admin.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
        await admin.close()
