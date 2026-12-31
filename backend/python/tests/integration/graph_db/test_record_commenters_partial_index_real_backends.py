"""``ensure_schema`` builds the index of the org's records whose ``commentersPartial`` is true, on a real Neo4j and ArangoDB.

The unit tests read the statements and the index list; these check what the store holds after a start. The PostgreSQL index is
a migration's: ``postgres/test_record_commenters_partial_index_pg.py``. Environment: NEO4J_IT_URI, ARANGO_IT_URL.
"""
from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.commenters import COMMENTERS_PARTIAL_FIELD
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("commenters-partial-index-it")


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "commenters_partial_it")
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(provider, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        # The connect helpers skip the DDL on a store that already has its constraints; a start always runs it.
        await provider.ensure_schema()
        yield provider


async def test_a_start_builds_the_index_of_the_orgs_marked_records(store: IGraphDBProvider) -> None:
    if isinstance(store, Neo4jProvider):
        rows = await store.client.execute_query(
            "SHOW INDEXES YIELD name, labelsOrTypes, properties, type RETURN name, labelsOrTypes, properties, type")
        found = {r["name"]: r for r in rows}
        ix = found.get("record_org_commenters_partial")
        assert ix is not None, sorted(found)
        assert (ix["labelsOrTypes"], ix["properties"], ix["type"]) == (["Record"], ["orgId", COMMENTERS_PARTIAL_FIELD], "RANGE")
        return
    indexes = await store.http_client.get_indexes(CollectionNames.RECORDS.value)
    (ix,) = [i for i in indexes if i.get("name") == "records_commenters_partial"] or [None]
    assert ix is not None, [i.get("name") for i in indexes]
    assert (ix["type"], ix["fields"], ix["sparse"], ix.get("unique", False)) == (
        "persistent", ["orgId", COMMENTERS_PARTIAL_FIELD], True, False)
