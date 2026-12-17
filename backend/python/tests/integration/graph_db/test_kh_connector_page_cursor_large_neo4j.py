"""A flat connector page read by cursor stays within a bounded query memory on a connector of tens of thousands of records (Neo4j).

A page read without a total ended its sorted node stream with ``ORDER BY ... LIMIT``, which the planner runs as a Top operator; on a
connector of 32k records that held about 190 MiB, past a 192 MiB per-query memory cap, so every cursor page after the first failed
in a deployment that sets one. The community server cannot set the cap from a test, so the test measures instead: it runs the page
statement under ``PROFILE`` and bounds the peak operator memory. It seeds a 40,000-record connector and walks 4 pages by cursor under
both sorts. The fixed statement peaks near 55 MiB; the old one above 190 MiB. The bound is 128 MiB.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD (see ``tests/integration/real_graph.py``).
"""

from __future__ import annotations

import contextlib
import os
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from neo4j import GraphDatabase

from app.core.org_context import OrgContext, bind
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

logger = logging.getLogger("kh-connector-page-cursor-large-it")
RECORDS = 40_000
FOLDERS = 40
BATCH = 5_000
PAGE = 200
PAGES = 4
PEAK_BOUND_MIB = 128


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    try:
        g = await connect_neo4j(logger, monkeypatch)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    run = uuid.uuid4().hex[:8]
    w = {"g": g, "org": f"org-{run}", "app": f"app-{run}", "run": run}
    async with contextlib.AsyncExitStack() as stack:
        async def clean() -> None:
            while True:
                gone = await g.client.execute_query(
                    "MATCH (n) WHERE n.connectorId = $app OR n.id = $app WITH n LIMIT 5000 DETACH DELETE n RETURN count(*) AS c",
                    parameters={"app": w["app"]})
                if not gone or not gone[0]["c"]:
                    break

        stack.push_async_callback(g.disconnect)
        stack.push_async_callback(clean)
        await g.client.execute_query(
            "CREATE (:App {id: $app, orgId: $org, type: 'KB', name: 'large'})", parameters={"app": w["app"], "org": w["org"]})
        await g.client.execute_query(
            """MATCH (a:App {id: $app}) UNWIND range(0, $folders - 1) AS f
               CREATE (a)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(:Record:KhFolder:KhInherits {
                   id: $run + '-f' + f, orgId: $org, connectorId: $app, connectorName: 'KB', khSortName: 'batch-' + f,
                   recordName: 'batch-' + f, sourceLastModifiedTimestamp: 1700000000000 + f})""",
            parameters={"app": w["app"], "org": w["org"], "run": run, "folders": FOLDERS})
        per = RECORDS // FOLDERS
        for f in range(FOLDERS):
            for start in range(0, per, BATCH):
                await g.client.execute_query(
                    """MATCH (a:App {id: $app}), (p:Record {id: $run + '-f' + $f})
                       UNWIND range($start, $stop - 1) AS i
                       CREATE (p)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(r:Record {
                           id: $run + '-r' + $f + '-' + i, orgId: $org, connectorId: $app, connectorName: 'KB',
                           khSortName: 'note-' + right('0000000' + toString($f * $per + i), 7), recordName: 'note',
                           mimeType: 'text/plain', indexingStatus: 'COMPLETED', sizeInBytes: 1000,
                           sourceLastModifiedTimestamp: 1700000000000 + (($f * $per + i) * 7919) % 1000003})
                       CREATE (r)-[:BELONGS_TO]->(a)""",
                    parameters={"app": w["app"], "org": w["org"], "run": run, "f": f, "per": per,
                                "start": start, "stop": min(start + BATCH, per)})
        yield w


def _peak(plan: Any) -> int:  # noqa: ANN401
    args = plan.get("args") or {}
    return max([args.get("GlobalMemory") or 0, args.get("Memory") or 0, *(_peak(c) for c in plan.get("children", []))])


@pytest.mark.parametrize(("sort_field", "sort_dir"), [("name", "ASC"), ("updatedAt", "DESC")])
async def test_cursor_pages_of_a_large_connector_stay_within_the_memory_bound(world: dict[str, Any], sort_field: str, sort_dir: str) -> None:
    g = world["g"]
    driver = GraphDatabase.driver(os.environ["NEO4J_IT_URI"], auth=("neo4j", os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")))
    peaks: list[int] = []
    original = g.client.execute_query

    async def profiled(query: str, parameters: dict | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if "UNWIND allNodes" not in query:
            return await original(query, parameters=parameters, **kw)
        text = query.replace("CYPHER replan=skip", "PROFILE", 1)
        with driver.session() as session:
            result = session.run(text, **(parameters or {}))
            rows = [r.data() for r in result]
            peaks.append(_peak(result.consume().profile or {}))
        return rows

    g.client.execute_query = profiled
    after = None
    seen: set[str] = set()
    try:
        with bind(OrgContext(org_id=world["org"], user_id="u", kind="user", source="jwt", request_id="r")):
            for number in range(1, PAGES + 1):
                page = await g.get_knowledge_hub_connector_page_v3(
                    world["app"], world["org"], ["u"], [world["app"]], None, limit=PAGE, flatten=True,
                    sort_field=sort_field, sort_dir=sort_dir, after=after, include_total=after is None,
                    filters={"node_types": ["record"]})
                rows = page["rows"]
                assert len(rows) == PAGE, f"page {number}"
                ids = {r["id"] for r in rows}
                assert not ids & seen, f"page {number} repeats a row"
                seen |= ids
                last = rows[-1]
                after = {"nullRank": last.get("nullRank", 0), "sortKey": last.get("sortKey"), "id": last["id"]}
    finally:
        driver.close()
    assert len(peaks) == PAGES
    assert max(peaks) <= PEAK_BOUND_MIB * 1024 * 1024, [round(p / 1048576) for p in peaks]
