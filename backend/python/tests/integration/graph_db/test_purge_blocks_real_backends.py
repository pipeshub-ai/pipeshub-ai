"""The code blocks of purged records on real Neo4j and ArangoDB (CG24): the purge removes them, a record re-created under
the same id keeps its new ones, a conflicting edge write leaves them whole (ArangoDB), and ``delete_orphan_blocks`` removes
only orphans. The cases are in ``purge_blocks_support.py``; PostgreSQL runs them in ``postgres/test_purge_blocks.py``.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest
from neo4j import AsyncGraphDatabase

from app.core.org_context import for_org
from app.services.graph_db.neo4j.neo4j_provider import (
    _ORPHAN_BLOCKS_HINT,
    _orphan_blocks_page,
)
from tests.integration.graph_db import purge_blocks_support as cases
from tests.integration.real_graph import (
    NEO4J_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends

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


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_the_janitor_removes_only_orphans(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.the_janitor_removes_only_orphans(graph, request.node.callspec.params["graph"])


@pytest.mark.parametrize("graph", BACKENDS, indirect=True)
async def test_the_janitor_delete_rechecks_the_record(graph: IGraphDBProvider, request: pytest.FixtureRequest) -> None:
    await cases.the_janitor_delete_rechecks_the_record(graph, request.node.callspec.params["graph"])


def _operators(plan: object) -> list[str]:
    return [str(plan.get("operatorType") or "")] + [o for c in plan.get("children") or [] for o in _operators(c)]


@pytest.mark.parametrize("graph", ["neo4j"], indirect=True)
async def test_the_neo4j_walk_seeks_the_index_in_its_order(graph: IGraphDBProvider) -> None:
    """R5: Limit over the seek of (orgId, recordGroupId, id); a Top or Sort would read every remaining entry per page."""
    org = uuid.uuid4().hex[:24]
    with for_org(org, job=cases.JOB):
        await graph.batch_upsert_nodes([cases.blk(f"r{i % 50}", org, i) for i in range(500)], cases.BLOCKS)
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            result = await session.run("PROFILE " + _orphan_blocks_page(_ORPHAN_BLOCKS_HINT),
                                       {"org": org, "gid": "g1", "bid": "r1-0", "limit": 20})
            rows = [r async for r in result]
            ops = _operators((await result.consume()).profile)
    finally:
        await driver.close()
    assert rows[0]["n"] == 20
    assert any("NodeIndexSeek" in o for o in ops), ops
    assert not any(o.split("@")[0] in ("Top", "Sort", "PartialTop", "PartialSort") for o in ops), ops
