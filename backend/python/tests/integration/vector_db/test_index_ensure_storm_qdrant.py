"""Real Qdrant: searches keep answering while hundreds of writers meet a collection whose payload indexes are unobserved.

Each CreateFieldIndex is an update that takes the collection's segment locks. A fleet of writers that each re-issued every
index at every existence-cache expiry stalled all searches on a 5.8M-point collection. Here the writers run against a real
server and the test counts what reached it.

Requires a Qdrant server (docker compose -f tests/integration/compose/vector-db.yml up -d).
Run: pytest tests/integration/vector_db/test_index_ensure_storm_qdrant.py -m integration --timeout=300
"""

import asyncio
import time
import uuid
from unittest.mock import MagicMock

import pytest

from app.services.permissions.mode import scope_fields_enabled
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.const.const import (
    PAYLOAD_KEYWORD_INDEXES,
    SCOPE_INTEGER_INDEXES,
    SCOPE_KEYWORD_INDEXES,
)
from app.services.vector_db.models import (
    CollectionConfig,
    HybridSearchRequest,
    VectorPoint,
)
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.integration.vector_db.helpers import (
    DIM,
    make_collection_config,
    make_dense,
    org_filter,
    strict_service,
)
from tests.support.vector_db import make_config_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

WRITERS = 200
SEEDED_POINTS = 20_000
SEARCH_DEADLINE_SECONDS = 15.0
CTX = RecordContext(org_id="org-ensure-storm")


@pytest.fixture
def qdrant(request: pytest.FixtureRequest) -> object:
    return strict_service(request, "qdrant")


def _points(count: int, start: int = 0) -> list[VectorPoint]:
    return [
        VectorPoint(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"ensure-storm/{start + i}")),
            dense_vector=make_dense([float((start + i) % 7), float((start + i) % 11), 1.0]),
            payload={
                "page_content": f"chunk {start + i}",
                "metadata": {"orgId": CTX.org_id, "virtualRecordId": f"r{(start + i) % 500}", "blockId": f"b{start + i}"},
            },
        )
        for i in range(count)
    ]


def _registry(service) -> CollectionRegistry:
    return CollectionRegistry(
        vector_db_service=service,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(make_config_service(), MagicMock()),
        logger=MagicMock(),
    )


async def test_searches_keep_answering_while_writers_ensure_a_collection(qdrant, monkeypatch) -> None:
    registry = _registry(qdrant)
    name = registry.resolve_write_collection(CTX)
    await qdrant.delete_collection(name)
    await qdrant.create_collection(name, make_collection_config())  # as an older release left it: no payload indexes
    try:
        for start in range(0, SEEDED_POINTS, 2000):
            await qdrant.upsert_points(name, _points(2000, start))

        created: list[str] = []
        real_create = qdrant.create_index

        async def counting_create(collection_name, field_name, field_schema) -> None:
            created.append(field_name)
            await real_create(collection_name, field_name, field_schema)

        monkeypatch.setattr(qdrant, "create_index", counting_create)

        latencies: list[float] = []
        stop = asyncio.Event()

        async def searcher() -> None:
            request = HybridSearchRequest(dense_query=make_dense([1.0, 2.0, 1.0]), filter=org_filter(CTX.org_id), limit=5)
            while not stop.is_set():
                started = time.monotonic()
                results = await asyncio.wait_for(
                    qdrant.query_nearest_points(name, [request]), timeout=SEARCH_DEADLINE_SECONDS
                )
                latencies.append(time.monotonic() - started)
                assert results[0], "a search over a seeded collection answered nothing"
                await asyncio.sleep(0.02)

        async def writer(index: int) -> None:
            await registry.ensure_collection(CTX, embedding_size=DIM)
            await qdrant.upsert_points(name, _points(5, SEEDED_POINTS + index * 5))

        searching = asyncio.ensure_future(searcher())
        try:
            await asyncio.gather(*(writer(i) for i in range(WRITERS)))
            # The cache expires (what the TTL does) and the same fleet arrives again.
            registry._existence.invalidate(name)
            await asyncio.gather(*(writer(WRITERS + i) for i in range(WRITERS)))
        finally:
            stop.set()
            await searching

        scope = (*SCOPE_KEYWORD_INDEXES, *SCOPE_INTEGER_INDEXES) if scope_fields_enabled() else ()
        wanted = {field for field, _ in (*PAYLOAD_KEYWORD_INDEXES, *scope)}
        assert sorted(created) == sorted(wanted), "each missing index is created once, and none again"
        info = await qdrant.client.get_collection(name)
        assert wanted <= set(info.payload_schema)
        assert registry.fence_ready(name)
        assert len(latencies) >= 5, "the searches ran alongside the ensure"
        assert max(latencies) < SEARCH_DEADLINE_SECONDS
    finally:
        await qdrant.delete_collection(name)
