"""
Integration tests for the Qdrant vector DB provider.

Requires: docker compose -f tests/integration/compose/vector-db.yml up -d
Run: pytest tests/integration/vector_db/test_qdrant_integration.py -m integration --timeout=120
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    SparseVector,
    VectorPoint,
)

from tests.integration.vector_db.helpers import (
    DIM,
    make_collection_config,
    make_dense,
    org_filter,
    point_id,
    sample_points,
)
from tests.integration.vector_db.conftest import make_collection

# loop_scope matches the module-scoped provider fixtures in conftest.
# Without it each test gets its own loop and the shared client raises
# "Event loop is closed" on first use.
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


def sample_points_with_sparse(org_id: str = "org1"):
    """Sample VectorPoints with sparse vectors for Qdrant."""
    base = sample_points(org_id)
    # Add minimal sparse vectors (SPLADE-like, not real BM25)
    base[0].sparse_vector = SparseVector(indices=[0, 10], values=[1.0, 0.5])
    base[1].sparse_vector = SparseVector(indices=[1, 11], values=[1.0, 0.5])
    base[2].sparse_vector = SparseVector(indices=[2, 12], values=[1.0, 0.5])
    return base


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestQdrantHealth:
    async def test_health_check_passes(self, qdrant_service):
        health = await qdrant_service.health_check()
        from app.services.vector_db.models import HealthStatus
        assert health.status == HealthStatus.HEALTHY

    async def test_capabilities_sparse(self, qdrant_service):
        caps = qdrant_service.get_capabilities()
        assert caps.supports_sparse_vectors is True
        assert caps.supports_server_side_text_search is False


# ---------------------------------------------------------------------------
# Collection lifecycle
# ---------------------------------------------------------------------------

class TestQdrantCollectionLifecycle:
    async def test_create_and_info(self, qdrant_service, monkeypatch):
        monkeypatch.delenv("QDRANT_MAX_SEGMENT_SIZE_KB", raising=False)
        col = make_collection("qdrant")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            info = await qdrant_service.get_collection_info(col)
            assert info.exists
            assert info.dense_dimension == DIM
            # The server keeps the optimizer settings the create sent.
            optimizers = (await qdrant_service.client.get_collection(col)).config.optimizer_config
            assert (optimizers.max_optimization_threads, optimizers.default_segment_number) == (1, 8)
            assert optimizers.max_segment_size == 300_000
        finally:
            await qdrant_service.delete_collection(col)

    async def test_reconcile_caps_the_segments_of_an_older_collection(self, qdrant_service, monkeypatch) -> None:
        # A collection made before the cap (left to Qdrant) gets it from reconcile, once, without a rebuild.
        col = make_collection("qdrant")
        cfg = make_collection_config()
        monkeypatch.setenv("QDRANT_MAX_SEGMENT_SIZE_KB", "0")
        try:
            await qdrant_service.create_collection(col, cfg)
            assert (await qdrant_service.client.get_collection(col)).config.optimizer_config.max_segment_size is None
            monkeypatch.delenv("QDRANT_MAX_SEGMENT_SIZE_KB")
            assert await qdrant_service.reconcile_storage_layout(col, cfg) == "optimizers.max_segment_size"
            assert (await qdrant_service.client.get_collection(col)).config.optimizer_config.max_segment_size == 300_000
            assert await qdrant_service.reconcile_storage_layout(col, cfg) is None
        finally:
            await qdrant_service.delete_collection(col)

    async def test_a_keyword_index_asked_on_disk_is_created_on_disk(self, qdrant_service) -> None:
        # What a new collection's keyword indexes are created with; without it the server's default placement stays.
        col = make_collection("qdrant")
        try:
            await qdrant_service.create_collection(col, make_collection_config())
            await qdrant_service.create_index(col, "orgId", {"type": "keyword", "on_disk": True})
            await qdrant_service.create_index(col, "connectorId", {"type": "keyword"})
            schema = (await qdrant_service.client.get_collection(col)).payload_schema
            assert schema["orgId"].params.on_disk is True
            assert not getattr(schema["connectorId"].params, "on_disk", None)
        finally:
            await qdrant_service.delete_collection(col)

    @pytest.mark.parametrize("asked, created", [(8, 8), (None, 32)])
    async def test_wal_capacity_is_the_smaller_of_the_operators_and_the_collections(
        self, qdrant_service, monkeypatch, asked, created,
    ) -> None:
        monkeypatch.delenv("QDRANT_WAL_CAPACITY_MB", raising=False)
        col = make_collection("qdrant_wal")
        dim = 3072  # an entity write batch at gemini-embedding-001's width: 64 points, about 1 MB in the log
        try:
            await qdrant_service.create_collection(col, CollectionConfig(embedding_size=dim, wal_capacity_mb=asked))
            raw = await qdrant_service.get_collection(col)
            assert raw.config.wal_config.wal_capacity_mb == created
            # 12 batches, about 9.4 MB of log: more than one 8 MB segment.
            for b in range(12):
                await qdrant_service.upsert_points(col, [
                    VectorPoint(id=point_id(f"wal-{b}-{i}"), dense_vector=[(b + i + j) % 7 / 7 + 0.1 for j in range(dim)],
                                payload={"page_content": f"entity {b}-{i}", "metadata": {"orgId": "org-wal"}})
                    for i in range(64)
                ])
            assert (await qdrant_service.get_collection_info(col)).points_count == 12 * 64
        finally:
            await qdrant_service.delete_collection(col)

    async def test_collection_exists(self, qdrant_service):
        col = make_collection("qdrant_ex")
        cfg = make_collection_config()
        await qdrant_service.create_collection(col, cfg)
        try:
            assert await qdrant_service.collection_exists(col)
        finally:
            await qdrant_service.delete_collection(col)
            assert not await qdrant_service.collection_exists(col)


# ---------------------------------------------------------------------------
# Upsert and query
# ---------------------------------------------------------------------------

class TestQdrantMemoryReport:
    async def test_the_report_reads_stored_vectors_and_cores_from_telemetry(self, qdrant_service) -> None:
        # Qdrant 1.20 telemetry at details_level 3 names each collection's stored vectors per name; the report
        # counts them for the collection and judges indexing next to search.
        col = make_collection("qdrant_memory")
        try:
            await qdrant_service.create_collection(col, make_collection_config())
            await qdrant_service.upsert_points(col, sample_points("org1"))
            report = await qdrant_service.memory_report()
            (fp,) = [c for c in report.collections if c.name == col]
            assert fp.stored_vectors == 3
            assert fp.max_segment_size_kb is None or fp.max_segment_size_kb > 0
            assert report.write_needed_bytes is not None and report.write_needed_bytes >= report.needed_bytes
            assert report.write_status in {"ok", "insufficient", "unknown"}
        finally:
            await qdrant_service.delete_collection(col)


class TestQdrantUpsertQuery:
    async def test_upsert_and_dense_query(self, qdrant_service):
        col = make_collection("qdrant_upsert")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            await qdrant_service.upsert_points(col, sample_points("org1"))

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=3,
            )
            results = (await qdrant_service.query_nearest_points(col, [req]))[0]
            assert len(results) > 0
            assert results[0].id == point_id("doc-python")
        finally:
            await qdrant_service.delete_collection(col)

    async def test_hybrid_sparse_dense_query(self, qdrant_service):
        """Qdrant RRF prefetch with sparse+dense vectors."""
        col = make_collection("qdrant_hybrid")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            await qdrant_service.upsert_points(col, sample_points_with_sparse("org1"))

            sparse_q = SparseVector(indices=[0, 10], values=[1.0, 0.5])
            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                sparse_query=sparse_q,
                limit=3,
            )
            results = (await qdrant_service.query_nearest_points(col, [req]))[0]
            assert results[0].id == point_id("doc-python")
        finally:
            await qdrant_service.delete_collection(col)

    async def test_filter_isolation(self, qdrant_service):
        col = make_collection("qdrant_filter")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            points_a = sample_points("org-a")
            points_b = [
                VectorPoint(
                    id=point_id("doc-b1"),
                    dense_vector=make_dense([0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                    payload={
                        "page_content": "Ruby on Rails",
                        "metadata": {"orgId": "org-b", "virtualRecordId": "rb1"},
                    },
                )
            ]
            await qdrant_service.upsert_points(col, points_a + points_b)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=10,
                filter=org_filter("org-a"),
            )
            results = (await qdrant_service.query_nearest_points(col, [req]))[0]
            ids = {r.id for r in results}
            assert point_id("doc-b1") not in ids
        finally:
            await qdrant_service.delete_collection(col)


# ---------------------------------------------------------------------------
# Delete, scroll, overwrite
# ---------------------------------------------------------------------------

class TestQdrantMutations:
    async def test_delete_points(self, qdrant_service):
        col = make_collection("qdrant_del")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            await qdrant_service.upsert_points(col, sample_points("org1"))

            del_filter = FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1"), FieldCondition(key="metadata.virtualRecordId", value="r1")]
            )
            await qdrant_service.delete_points(col, del_filter)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=5,
            )
            results = (await qdrant_service.query_nearest_points(col, [req]))[0]
            assert not any(r.id == point_id("doc-python") for r in results)
        finally:
            await qdrant_service.delete_collection(col)

    async def test_scroll(self, qdrant_service):
        col = make_collection("qdrant_scroll")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            await qdrant_service.upsert_points(col, sample_points("org1"))

            result = await qdrant_service.scroll(col, FilterExpression(), limit=10)
            assert len(result.points) == 3
        finally:
            await qdrant_service.delete_collection(col)

    async def test_overwrite_payload(self, qdrant_service):
        col = make_collection("qdrant_overwrite")
        cfg = make_collection_config()
        try:
            await qdrant_service.create_collection(col, cfg)
            await qdrant_service.upsert_points(col, sample_points("org1"))

            update_filter = FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1"), FieldCondition(key="metadata.virtualRecordId", value="r1")]
            )
            await qdrant_service.overwrite_payload(
                col, {"status": "archived"}, update_filter
            )
            # No assertion — just verify it doesn't raise
        finally:
            await qdrant_service.delete_collection(col)


# ---------------------------------------------------------------------------
# One re-score for the collection (rescored_once)
# ---------------------------------------------------------------------------

class TestOneRescoreForTheCollection:
    async def test_the_pool_keeps_the_access_filter_and_the_exact_ranking(self, qdrant_service, monkeypatch) -> None:
        """Qdrant applies the request's filter to the pool as well: no other org's point, and no point outside the reader's
        records, takes a place in it, however much nearer it is."""
        from app.services.vector_db.qdrant import qdrant as provider

        col = make_collection("qdrant")
        near, far = [1.0] + [0.0] * (DIM - 1), [0.0, 1.0] + [0.0] * (DIM - 2)

        def vector(i: int) -> list[float]:
            return [a + b * (0.2 + i / 500) for a, b in zip(near, far, strict=True)]

        def points(org: str, first: int, vectors) -> list[VectorPoint]:
            return [
                VectorPoint(id=point_id(f"{org}-{i}"), dense_vector=v, payload={"metadata": {"orgId": org, "virtualRecordId": f"v{i % 2}"}})
                for i, v in enumerate(vectors, first)
            ]

        sent = []
        monkeypatch.setattr(provider, "rescored_once", lambda leg, q, n, _real=provider.rescored_once: sent.append(_real(leg, q, n)) or sent[-1])
        try:
            await qdrant_service.create_collection(col, make_collection_config())
            # 1,500 points of another org nearer than anything the reader may see: a pool picked without the filter holds only those.
            await qdrant_service.upsert_points(col, points("other", 0, [near] * 1500))
            await qdrant_service.upsert_points(col, points("org1", 0, [vector(i) for i in range(400)]))
            flt = await qdrant_service.filter_collection(must={"orgId": "org1", "virtualRecordId": "v1"})
            request = HybridSearchRequest(dense_query=near, filter=flt, limit=60)
            await qdrant_service._dense_quantization(col)
            qdrant_service._collection_sizes()[col] = (40, 1_000_000, frozenset())  # as a large collection has
            monkeypatch.setattr(qdrant_service, "_admits_many", AsyncMock(return_value=True))
            [found] = await qdrant_service.query_nearest_points(col, [request])
        finally:
            await qdrant_service.delete_collection(col)
        assert sent and sent[-1].prefetch
        assert [hit.id for hit in found] == [point_id(f"org1-{i}") for i in range(1, 121, 2)]
