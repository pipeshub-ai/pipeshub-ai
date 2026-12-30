"""``update_queued_duplicates_status`` lists the copies it promoted (``promoted_ids``), on a real Neo4j and ArangoDB.

Only the copies the call wrote: not the reference, not a copy of another org, not one that is no longer QUEUED. PostgreSQL
has the same test in postgres/test_sync_state.py. Runs in backend-matrix on both graph jobs (NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import FileRecord, RecordType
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

RECORDS = CollectionNames.RECORDS.value
QUEUED = ProgressStatus.QUEUED.value
COMPLETED = ProgressStatus.COMPLETED.value
logger = logging.getLogger("promoted-ids-it")


class _Store:
    def __init__(self, graph: IGraphDBProvider, run: str) -> None:
        self.graph = graph
        self.run = run
        self.org = f"org-{run}"
        self.keys: list[str] = []

    async def add(self, name: str, *, status: str, md5: str, org: str | None = None, **extra: object) -> str:
        key = f"{name}-{self.run}"
        record = FileRecord(
            id=key, org_id=org or self.org, record_name=key, record_type=RecordType.FILE, external_record_id=f"ext-{key}",
            version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.WEB, connector_id=f"conn-{self.run}",
            mime_type="text/html", is_file=True, indexing_status=status, md5_hash=md5, size_in_bytes=5,
        )
        assert await self.graph.batch_upsert_nodes([{**record.to_arango_base_record(), **extra}], RECORDS)
        self.keys.append(key)
        return key


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Store]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "promoted_ids_it")
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        s = _Store(graph, uuid.uuid4().hex[:10])

        async def remove() -> None:
            with contextlib.suppress(Exception):
                if isinstance(graph, Neo4jProvider):
                    await graph.client.execute_query("MATCH (n) WHERE n.id ENDS WITH $run DETACH DELETE n", parameters={"run": s.run})
                else:
                    await graph.delete_nodes_and_edges(s.keys, RECORDS)

        cleanup.push_async_callback(remove)
        yield s


async def test_promoted_ids_gets_the_copies_the_promotion_wrote(store: _Store) -> None:
    md5 = f"m-{store.run}"
    ref = await store.add("ref", status=COMPLETED, md5=md5, extractionStatus=COMPLETED)
    first = await store.add("q1", status=QUEUED, md5=md5)
    second = await store.add("q2", status=QUEUED, md5=md5)
    await store.add("done", status=COMPLETED, md5=md5)
    await store.add("elsewhere", status=QUEUED, md5=md5, org=f"other-{store.run}")
    promoted = ["earlier"]

    assert await store.graph.update_queued_duplicates_status(ref, COMPLETED, f"v-{store.run}", promoted_ids=promoted, run_md5=md5) == 2

    assert promoted[0] == "earlier" and sorted(promoted[1:]) == sorted([first, second])
    again: list[str] = []
    assert await store.graph.update_queued_duplicates_status(ref, COMPLETED, f"v-{store.run}", promoted_ids=again, run_md5=md5) == 0
    assert again == []
