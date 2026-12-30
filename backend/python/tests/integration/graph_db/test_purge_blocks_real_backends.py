"""The code blocks of purged records on real Neo4j and ArangoDB (CG24): the purge removes them, a record re-created under
the same id keeps its new ones, a conflicting edge write leaves them whole (ArangoDB), and ``delete_orphan_blocks`` removes
only orphans. The cases are in ``purge_blocks_support.py``; PostgreSQL runs them in ``postgres/test_purge_blocks.py``.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db import purge_blocks_support as cases
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("purge-blocks-it")
BACKENDS = ["neo4j", "arango"]


@pytest.fixture
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "purge_blocks_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_the_purge_removes_the_blocks_of_what_it_purged(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.purge_removes_the_blocks(graph, request.node.callspec.params["graph"])


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_a_record_recreated_under_its_id_keeps_its_blocks(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.a_record_recreated_under_its_id_keeps_its_blocks(graph, request.node.callspec.params["graph"])


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_a_conflicting_edge_write_raises_and_keeps_the_blocks_whole(graph: IGraphDBProvider) -> None:
    await cases.a_conflicting_edge_write_keeps_the_blocks_whole(graph)


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_the_janitor_under_a_conflicting_edge_write_raises_and_keeps_the_blocks_whole(graph: IGraphDBProvider) -> None:
    await cases.a_conflicting_edge_write_keeps_the_blocks_whole(graph, janitor=True)


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
@pytest.mark.parametrize("janitor", [False, True])
async def test_a_conflicting_block_write_raises_and_keeps_the_blocks_whole(graph: IGraphDBProvider, janitor: bool) -> None:
    await cases.a_conflicting_block_write_keeps_the_blocks_whole(graph, janitor=janitor)


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_a_block_removal_skipped_on_a_conflict_is_not_counted(graph: IGraphDBProvider) -> None:
    await cases.a_skipped_block_removal_is_not_counted(graph)


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_the_janitor_removes_only_orphans(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.the_janitor_removes_only_orphans(graph, request.node.callspec.params["graph"])


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_the_janitor_delete_rechecks_the_record(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.the_janitor_delete_rechecks_the_record(graph, request.node.callspec.params["graph"])


async def _rows_read(graph: Any, backend: str, query: str, parameters: dict) -> int:  # noqa: ANN401
    """Neo4j: the most rows any operator of the plan produced. ArangoDB: index and full-scan entries read."""
    if backend == "neo4j":
        async with graph.client.driver.session() as session:
            result = await session.run("PROFILE " + query, parameters)
            _ = [row async for row in result]
            profile = (await result.consume()).profile

        def most(node: dict) -> int:
            return max([node.get("rows", 0), *(most(child) for child in node.get("children", []))])

        return most(profile)
    client = graph.http_client
    session = await client._get_session()
    body = {"query": query, "bindVars": parameters, "batchSize": 5000}
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/cursor", json=body) as response:
        stats = (await response.json())["extra"]["stats"]
    return stats["scannedIndex"] + stats["scannedFull"]


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_a_late_page_reads_about_its_limit(
    graph: IGraphDBProvider, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of the walk reads about its limit wherever its cursor is: a seek from the start of the cursor's record group
    (Neo4j) or a sort of the rest of the org (ArangoDB) reads every block before or after it, so a pass costs the square of a
    repository. 600 blocks in one record group and 100 in the next. Neo4j: the cursor 10 blocks before the end of the first
    group, so the page crosses into the second. ArangoDB: the cursor in the second record, with 670 blocks after it."""
    backend = request.node.callspec.params["graph"]
    org, limit = uuid.uuid4().hex[:24], 20
    blocks = [cases.blk(f"r{i // 20:03d}", org, i % 20) for i in range(600)]
    blocks += [{**cases.blk(f"s{i // 20:03d}", org, i % 20), "recordGroupId": "g2"} for i in range(100)]
    with for_org(org, job=cases.JOB):
        for start in range(0, len(blocks), 200):
            await graph.batch_upsert_nodes(blocks[start:start + 200], cases.BLOCKS)
    if backend == "neo4j":
        await graph.client.execute_query("CALL db.awaitIndexes(120)")      # a fresh store: the hint needs the index ONLINE
        first = sorted(b["_key"] for b in blocks[:600])
        after = ["g1", first[-11]]
    else:
        after = ["r001", "function:f00009"]                                   # (recordId, qualifiedName)
    sent: list[tuple[str, dict]] = []
    owner, name = (graph.client, "execute_query") if backend == "neo4j" else (graph.http_client, "execute_aql")
    execute = getattr(owner, name)

    async def recording(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(kwargs.get("parameters") or kwargs.get("bind_vars") or {})))
        return await execute(query, *args, **kwargs)

    monkeypatch.setattr(owner, name, recording)
    with for_org(org, job=cases.JOB):
        page = await graph.delete_orphan_blocks(org, after=after, limit=limit, older_than_ms=cases.FLOOR, dry_run=True)
    monkeypatch.setattr(owner, name, execute)
    assert page["examined"] == limit
    walk = [(q, p) for q, p in sent if "collect(b) AS page" in q or "COLLECT rid" in q]
    assert len(walk) == (2 if backend == "neo4j" else 1), walk     # Neo4j: the rest of the group, then the groups after it
    for query, parameters in walk:
        assert await _rows_read(graph, backend, query, parameters) <= 2 * limit, query
        # The rows alone do not pin the hint: at this size the planner may find the index by itself.
        assert ("USING INDEX SEEK b:Block(orgId, recordGroupId, id)" if backend == "neo4j" else "forceIndexHint: true") in query
