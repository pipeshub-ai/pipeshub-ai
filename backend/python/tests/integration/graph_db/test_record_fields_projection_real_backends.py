"""``get_records_by_record_ids(fields=...)`` on Neo4j and ArangoDB: the whole read restricted to the asked fields and the key,
the same records (another org's and trashed ones left out either way). The PostgreSQL twin is
``postgres/test_record_fields_projection_pg.py``. Runs in backend-matrix on both graph jobs.
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD."""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from tests.integration.graph_db.record_projection_contract import (
    assert_projection_matches_the_whole_read,
)
from tests.integration.graph_permissions.fixture_graph import rec
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("record-fields-projection-it")
ARANGO_DB = "record_fields_projection_it"


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    try:
        yield provider
    finally:
        with contextlib.suppress(Exception):
            await provider.disconnect()


async def test_a_projection_is_the_whole_record_cut_to_the_asked_fields(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, other = f"org-{run}", f"other-{run}"

    def doc(key: str, org_id: str, **extra: object) -> dict:
        # The record fields the stores' schemas require (as the harness's own records carry them), plus what the reads show.
        props = rec(key, f"name {key}", connector_id=f"c-{run}", virtualRecordId=f"v-{key}", indexingStatus="COMPLETED",
                    updatedAtTimestamp=2, **extra)["props"]
        return {**props, "_key": key, "id": key, "orgId": org_id}

    ids = [f"r{i}-{run}" for i in range(4)]
    docs = [doc(ids[0], org, mimeType="application/pdf", webUrl="https://x.test/0"),
            doc(ids[1], org),  # no mimeType: absent in both reads
            doc(ids[2], org, mimeType="text/plain", isDeleted=True),  # trashed: in neither
            doc(ids[3], other, mimeType="text/plain")]  # another org: in neither
    with for_org(other, job="record-fields-projection-it"):
        assert await graph.batch_upsert_nodes(docs[3:], collection=CollectionNames.RECORDS.value)
    try:
        with for_org(org, job="record-fields-projection-it"):
            assert await graph.batch_upsert_nodes(docs[:3], collection=CollectionNames.RECORDS.value)
            await assert_projection_matches_the_whole_read(graph, ids, org, expect=2)
    finally:
        for org_id, keys in ((org, ids[:3]), (other, ids[3:])):
            with for_org(org_id, job="record-fields-projection-it"), contextlib.suppress(Exception):
                await graph.delete_nodes(keys, CollectionNames.RECORDS.value)
