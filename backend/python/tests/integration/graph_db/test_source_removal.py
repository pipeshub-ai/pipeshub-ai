"""Removing a custom source and erasing an org on a real Neo4j and a real ArangoDB (PostgreSQL:
``postgres/test_source_removal_pg.py``)."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for
from tests.integration.graph_db import source_removal_cases as cases
from tests.integration.graph_db.ingest_rows_contract import Harness, case_id
from tests.integration.real_graph import connect_arango, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LOG = logging.getLogger("source-removal-it")
NAMES = dict(zip(("ledger", "details", "sessions", "uploads", "waiting"), INGEST_COLLECTIONS, strict=True))


class GraphHarness(Harness):
    async def left(self, org: str, connector: str) -> dict[str, int]:
        with self.scope(org):
            return {
                name: await self.provider.count_nodes_by_filters(
                    collection, filters={"orgId": org, "connectorId": connector})
                for name, collection in NAMES.items()
            }


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.World]:
    provider = await (
        connect_neo4j(LOG, monkeypatch) if request.param == "neo4j" else connect_arango(LOG, "source_removal_it"))
    store = ingest_rows_for(provider)
    if request.param == "arango":
        await store.ensure_schema()
    h = GraphHarness(provider, store, [*INGEST_COLLECTIONS, CollectionNames.APPS.value])
    try:
        yield cases.World(h)
    finally:
        await h.clean_up()
        await provider.disconnect()


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_source_removal(world: cases.World, case) -> None:
    await case(world)
