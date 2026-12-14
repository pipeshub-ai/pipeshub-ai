"""Neo4j: a page of the parked-while-off walk (``get_documents_paginated`` keyed on id after the last key) reads the index in order and its db hits
do not grow with the connector's matches.

Neo4j reads index order only when the ORDER BY names the index's properties in sequence; a filter outside the index (the org was one) sits in the
keyset's ORDER BY and every page sorted all the connector's matches. Run alone on Neo4j: ``NEO4J_IT_URI`` (backend-matrix graph jobs set it).
"""
from __future__ import annotations

from typing import Any

import pytest

from app import indexing_main
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.indexing.connector_off_events import CONNECTOR_OFF
from tests.integration.graph_db.test_waiting_record_pages_real_backends import (
    neo4j_profile,
)
from tests.integration.graph_db.waiting_pages_support import (
    World,
    record_doc,
    world_fixture,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

world = world_fixture(("neo4j",))
PAGE = 100


async def _page_cost(w: World, filters: dict[str, Any], after: str) -> tuple[int, list[str]]:
    """The statement ``get_documents_paginated`` sends for this page, as the provider builds it, read from PROFILE."""
    sent: list[tuple[str, dict]] = []
    real = w.provider.client.execute_query

    async def spy(query: str, parameters: dict | None = None, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(parameters or {})))
        return await real(query, parameters, *a, **kw)

    w.provider.client.execute_query = spy  # type: ignore[method-assign]
    try:
        await w.provider.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=PAGE, filters=filters, sort_field="_key", after_key=after, raise_on_error=True)
    finally:
        w.provider.client.execute_query = real  # type: ignore[method-assign]
    query, params = sent[-1]
    return await neo4j_profile(w, query, **params)


async def _seed(w: World, matches: int) -> str:
    c = w.connector("c1")
    off, reason = ProgressStatus.AUTO_INDEX_OFF.value, CONNECTOR_OFF
    await w.seed([record_doc(w.key(f"r{i:05d}"), w.org, c, off, reason=reason) for i in range(matches)]
                 + [record_doc(w.key(f"o{i:05d}"), w.other_org, c, off, reason=reason) for i in range(matches)])
    await w.provider.client.execute_query("CALL db.awaitIndexes(86400)")      # a populating index is not used by the planner
    return c


@pytest.mark.parametrize("matches", [2_000, 8_000])
async def test_a_page_of_the_walk_reads_its_index_in_order_and_costs_the_page(world: World, matches: int) -> None:
    connector = await _seed(world, matches)
    after = world.key(f"r{matches // 2:05d}")
    hits, ops = await _page_cost(world, indexing_main._parked_while_off_filters(connector), after)

    assert not {"Sort", "Top", "PartialTop"} & set(ops), ops
    assert hits < PAGE * 12, (hits, ops)      # a page, not the connector's matches


async def test_a_filter_outside_the_index_makes_every_page_sort_the_matches(world: World) -> None:
    """The negative control: the walk's old filters (with the org) cost the connector's matches on every page."""
    connector = await _seed(world, 4_000)
    filters = {**indexing_main._parked_while_off_filters(connector), "orgId": world.org}
    hits, ops = await _page_cost(world, filters, world.key("r02000"))

    assert {"Sort", "Top", "PartialTop"} & set(ops) and hits > PAGE * 12, (hits, ops)
