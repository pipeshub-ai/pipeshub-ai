"""A flat connector page read by cursor stays within a bounded query memory on a connector of tens of thousands of records (Neo4j).

A page read without a total ended its sorted node stream with ``ORDER BY ... LIMIT``, which the planner runs as a Top operator. On a
connector of 40,000 records that held about 894 MiB (measured under ``PROFILE`` on an uncapped store), so on a store that caps a query
(the CI service sets ``db.memory.transaction.max=200m``, as production does) every cursor page after the first failed with a memory
error. The test seeds a 40,000-record connector, walks 4 pages by cursor under both sorts on the stamped listing path, and bounds each
page statement's peak operator memory at 128 MiB under ``PROFILE``; the fixed statement peaks at 53-67 MiB. It also asserts that no
ERROR is logged and that the teardown leaves no node of its connector behind.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD (see ``tests/integration/real_graph.py``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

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
    # The stamp migration's flag, as production has it once every node carries listing state: the stamped listing path.
    g.config_service.get_config = AsyncMock(return_value={"done": True})
    w = {"g": g, "org": f"org-{run}", "app": f"app-{run}", "run": run}
    async with contextlib.AsyncExitStack() as stack:
        async def clean() -> None:
            # Small transactions: one delete of thousands of nodes is charged to a single query and runs past a capped store's limit.
            for where in ("n.connectorId = $app", "n.id = $app"):
                while True:
                    gone = await g.client.execute_query(
                        f"MATCH (n) WHERE {where} WITH n LIMIT 1000 DETACH DELETE n RETURN count(*) AS c",
                        parameters={"app": w["app"]})
                    if not gone or not gone[0]["c"]:
                        break
            left = await g.client.execute_query(
                "MATCH (n) WHERE n.connectorId = $app OR n.id = $app RETURN count(n) AS c", parameters={"app": w["app"]})
            assert left[0]["c"] == 0, "the fixture was not removed"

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


def _peak(plan: Any) -> int | None:  # noqa: ANN401
    """The largest memory figure anywhere in the plan, or None when no operator reported one (not a measured zero)."""
    args = plan.get("args") or {}
    seen = [v for v in (args.get("GlobalMemory"), args.get("Memory")) if isinstance(v, (int, float))]
    seen += [p for p in (_peak(c) for c in plan.get("children", [])) if p is not None]
    return max(seen) if seen else None


@pytest.mark.parametrize(("sort_field", "sort_dir"), [("name", "ASC"), ("updatedAt", "DESC")])
async def test_cursor_pages_of_a_large_connector_stay_within_the_memory_bound(
    world: dict[str, Any], sort_field: str, sort_dir: str, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    g = world["g"]
    driver = GraphDatabase.driver(os.environ["NEO4J_IT_URI"], auth=("neo4j", os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")))
    peaks: list[int] = []
    original = g.client.execute_query

    async def profiled(query: str, parameters: dict | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        # The EXPLAIN that plans a cold statement before its read (`_kh_explain`) reads nothing, and PROFILE is refused on it.
        if "UNWIND allNodes" not in query or re.match(r"^\s*(?:CYPHER replan=\w+\s+)?EXPLAIN\s", query):
            return await original(query, parameters=parameters, **kw)
        # PROFILE whatever the provider's optional query prefix: without a profile the memory bound would measure nothing.
        text = "PROFILE " + query.replace("CYPHER replan=skip", "", 1).lstrip()
        with driver.session() as session:
            result = session.run(text, **(parameters or {}))
            rows = [r.data() for r in result]
            profile = result.consume().profile
            assert profile, "the page statement ran without a profile"
            peak = _peak(profile)
            assert peak is not None, "the page statement's profile reported no memory figure"
            peaks.append(peak)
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
                assert len(ids) == len(rows), f"page {number} holds a row twice"
                assert not ids & seen, f"page {number} repeats a row"
                seen |= ids
                last = rows[-1]
                after = {"nullRank": last.get("nullRank", 0), "sortKey": last.get("sortKey"), "id": last["id"]}
    finally:
        driver.close()
    assert len(peaks) == PAGES
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], "an ERROR was logged"
    assert max(peaks) <= PEAK_BOUND_MIB * 1024 * 1024, [round(p / 1048576) for p in peaks]
