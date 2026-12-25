"""``stale_record_writes_contract`` against a real Neo4j and a real ArangoDB.

Requires the graph stack from
deployment/docker-compose/integration/docker-compose.integration.graph-db.yml (NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD; the defaults match it).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from tests.integration.graph_db.stale_record_writes_contract import (
    RECORDS,
    logger,
    test_a_record_read_before_a_replace_keeps_the_new_content_fields,  # noqa: F401 -- collected here
    test_a_row_read_for_a_save_cannot_be_changed_before_the_commit,  # noqa: F401
    world,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        provider = (
            await connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
            else await connect_arango(logger, "stale_record_writes_it")
        )
    except Exception as e:
        backend_unavailable(request.param, e)
    yield provider
    await provider.disconnect()


@pytest.fixture
def org_id() -> str:
    return uuid.uuid4().hex[:24]


async def test_the_row_of_another_org_is_neither_taken_nor_given_this_org(graph: object, org_id: str) -> None:
    processor, record_id = await world(graph, org_id)
    stale = await graph.get_file_record_by_id(record_id)
    theirs = {"orgId": f"other-{record_id}", "md5Checksum": "theirs", "sizeInBytes": 99}
    assert await graph.update_node(record_id, RECORDS, theirs)

    async with processor.data_store_provider.transaction() as tx_store:
        await tx_store._keep_content_stored_since([stale])
        row = await tx_store.get_record_by_key(record_id)

    assert (stale.md5_hash, stale.size_in_bytes) == ("old", 3)
    assert row["orgId"] == theirs["orgId"]
