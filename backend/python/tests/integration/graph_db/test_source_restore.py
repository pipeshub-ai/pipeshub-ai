"""A custom source after a restore from backup on a real Neo4j and a real ArangoDB (PostgreSQL:
``postgres/test_source_restore_pg.py``)."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for
from tests.integration.graph_db import source_restore_cases as cases
from tests.integration.graph_db.ingest_rows_contract import Harness, case_id
from tests.integration.real_graph import connect_arango, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LOG = logging.getLogger("source-restore-it")


@pytest.fixture(params=["neo4j", "arango"])
async def harness(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    provider = await (
        connect_neo4j(LOG, monkeypatch) if request.param == "neo4j" else connect_arango(LOG, "source_restore_it"))
    store = ingest_rows_for(provider)
    if request.param == "arango":
        await store.ensure_schema()
    h = Harness(provider, store, list(INGEST_COLLECTIONS))
    try:
        yield h
    finally:
        await h.clean_up()
        await provider.disconnect()


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_source_restore(harness: Harness, monkeypatch: pytest.MonkeyPatch, case) -> None:
    await case(harness, monkeypatch)
