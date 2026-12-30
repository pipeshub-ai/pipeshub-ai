"""
Integration tests for the OpenSearch vector DB provider.

Requires: docker compose -f tests/integration/compose/vector-db.yml up -d
Run: pytest tests/integration/vector_db/test_opensearch_integration.py -m integration --timeout=120
"""

import asyncio
import pytest

from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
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


async def _refresh(svc, col: str) -> None:
    """Force an OpenSearch index refresh so documents are immediately searchable."""
    try:
        await svc.client.indices.refresh(index=col)
    except Exception:
        await asyncio.sleep(1.0)


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestOpenSearchHealth:
    async def test_health_check_passes(self, opensearch_service):
        health = await opensearch_service.health_check()
        from app.services.vector_db.models import HealthStatus
        assert health.status == HealthStatus.HEALTHY

    async def test_capabilities(self, opensearch_service):
        caps = opensearch_service.get_capabilities()
        assert caps.supports_server_side_text_search is True
        assert caps.supports_sparse_vectors is False


# ---------------------------------------------------------------------------
# Collection lifecycle
# ---------------------------------------------------------------------------

class TestOpenSearchCollectionLifecycle:
    async def test_create_and_info(self, opensearch_service):
        col = make_collection("os")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            info = await opensearch_service.get_collection_info(col)
            assert info.exists
            assert info.dense_dimension == DIM
        finally:
            await opensearch_service.delete_collection(col)

    async def test_create_idempotent(self, opensearch_service):
        col = make_collection("os_idem")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.create_collection(col, cfg)  # should not raise
        finally:
            await opensearch_service.delete_collection(col)

    async def test_collection_exists(self, opensearch_service):
        col = make_collection("os_exists")
        cfg = make_collection_config()
        await opensearch_service.create_collection(col, cfg)
        try:
            assert await opensearch_service.collection_exists(col)
        finally:
            await opensearch_service.delete_collection(col)
            assert not await opensearch_service.collection_exists(col)


# ---------------------------------------------------------------------------
# Upsert and hybrid query
# ---------------------------------------------------------------------------

class TestOpenSearchUpsertQuery:
    async def test_upsert_and_dense_query(self, opensearch_service):
        col = make_collection("os_upsert")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=3,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert len(results) > 0
            assert results[0].id == point_id("doc-python")
        finally:
            await opensearch_service.delete_collection(col)

    async def test_hybrid_rrf_query(self, opensearch_service):
        """RRF pipeline should fuse BM25 + KNN legs; doc matching both legs ranks higher."""
        col = make_collection("os_rrf")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                text_query="Python programming language",
                limit=3,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            ids = [r.id for r in results]
            # doc-python matches both dense and text, should be first
            assert ids[0] == point_id("doc-python")
        finally:
            await opensearch_service.delete_collection(col)

    async def test_filter_isolation(self, opensearch_service):
        """orgId filter must isolate results per tenant."""
        col = make_collection("os_filter")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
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
            await opensearch_service.upsert_points(col, points_a + points_b)
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=10,
                filter=org_filter("org-a"),
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            ids = {r.id for r in results}
            assert point_id("doc-b1") not in ids
        finally:
            await opensearch_service.delete_collection(col)

    async def test_should_filter_with_accessible_ids(self, opensearch_service):
        """should filter with virtualRecordId list (accessible-ID tenant separation precursor)."""
        col = make_collection("os_should")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            # Only allow r1, r2
            filter_expr = FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1")],
                should=[
                    FieldCondition(key="metadata.virtualRecordId", value="r1"),
                    FieldCondition(key="metadata.virtualRecordId", value="r2"),
                ],
            )
            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=10,
                filter=filter_expr,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            ids = {r.id for r in results}
            assert point_id("doc-cooking") not in ids
        finally:
            await opensearch_service.delete_collection(col)


# ---------------------------------------------------------------------------
# Delete, scroll, overwrite
# ---------------------------------------------------------------------------

class TestOpenSearchMutations:
    async def test_delete_points(self, opensearch_service):
        col = make_collection("os_del")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            del_filter = FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1"), FieldCondition(key="metadata.virtualRecordId", value="r1")]
            )
            await opensearch_service.delete_points(col, del_filter)
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=5,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert not any(r.id == point_id("doc-python") for r in results)
        finally:
            await opensearch_service.delete_collection(col)

    async def test_delete_removes_a_point_indexed_since_the_last_refresh(self, opensearch_service) -> None:
        """A record indexed and deleted before the next refresh must not turn up once the index refreshes."""
        col = make_collection("os_del_unrefreshed")
        try:
            await opensearch_service.create_collection(col, make_collection_config())
            await opensearch_service.upsert_points(col, sample_points("org1"))  # no refresh

            await opensearch_service.delete_points(
                col, FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org1")]),
            )
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]), limit=5)
            assert (await opensearch_service.query_nearest_points(col, [req]))[0] == []
        finally:
            await opensearch_service.delete_collection(col)

    async def test_delete_sees_a_recent_write_when_the_index_never_refreshes_by_itself(self, opensearch_service) -> None:
        """refresh_interval -1 (a bulk load, a restore): nothing becomes visible on its own, so a delete cannot
        rely on the 30 s interval."""
        col = make_collection("os_del_no_refresh")
        try:
            await opensearch_service.create_collection(col, make_collection_config())
            await opensearch_service.client.indices.put_settings(index=col, body={"index": {"refresh_interval": "-1"}})
            await opensearch_service.upsert_points(col, sample_points("org1"))
            # Older than the default 30 s interval would explain: with -1 the point is still not visible.
            aged = {k: t - 120 for k, t in opensearch_service._unrefreshed[col].items()}
            opensearch_service._unrefreshed[col] = aged

            await opensearch_service.delete_points(
                col, FilterExpression(must=[
                    FieldCondition(key="metadata.orgId", value="org1"),
                    FieldCondition(key="metadata.virtualRecordId", value="r1"),
                ]),
            )
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]), limit=5)
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert not any(r.id == point_id("doc-python") for r in results)
        finally:
            await opensearch_service.delete_collection(col)

    async def test_delete_removes_a_point_rewritten_since_the_last_refresh(self, opensearch_service) -> None:
        """delete_by_query sees the last refreshed view, so a rewritten point is a version conflict that
        conflicts=proceed skips; the point must still go."""
        col = make_collection("os_del_conflict")
        try:
            await opensearch_service.create_collection(col, make_collection_config())
            points = sample_points("org1")
            await opensearch_service.upsert_points(col, points)
            await _refresh(opensearch_service, col)
            await opensearch_service.upsert_points(col, points)  # new versions, not refreshed

            await opensearch_service.delete_points(
                col, FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org1")]),
            )

            assert await opensearch_service.retrieve_points(col, [p.id for p in points]) == []
        finally:
            await opensearch_service.delete_collection(col)

    async def test_set_payload_reaches_a_point_indexed_since_the_last_refresh(self, opensearch_service) -> None:
        """update_by_query sees the last refreshed view: a point written a moment ago (the membership resync right after a write) must
        still take the new payload."""
        col = make_collection("os_set_unrefreshed")
        try:
            await opensearch_service.create_collection(col, make_collection_config())
            points = sample_points("org1")
            await opensearch_service.upsert_points(col, points)  # no refresh

            await opensearch_service.set_payload(
                col, {"connectorIds": ["c2"]},
                FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org1")]),
            )

            held = await opensearch_service.retrieve_points(col, [p.id for p in points])
            assert len(held) == 3 and all(p.payload.get("connectorIds") == ["c2"] for p in held), [p.payload.get("connectorIds") for p in held]
        finally:
            await opensearch_service.delete_collection(col)

    async def test_two_updates_in_a_row_of_a_point_written_a_moment_ago_both_land(self, opensearch_service) -> None:
        """The scope write and then the membership write of one resync: the second searched the old version of what the first updated, hit a
        version conflict that conflicts=proceed skips, and changed nothing."""
        col = make_collection("os_set_twice")
        try:
            await opensearch_service.create_collection(col, make_collection_config())
            points = sample_points("org1")
            await opensearch_service.upsert_points(col, points)  # no refresh
            org1 = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org1")])

            await opensearch_service.set_payload(col, {"stamp": "s1"}, org1)
            await opensearch_service.set_payload(col, {"connectorIds": ["c2"]}, org1)

            held = await opensearch_service.retrieve_points(col, [p.id for p in points])
            assert len(held) == 3 and all(p.payload.get("connectorIds") == ["c2"] for p in held), [p.payload for p in held]
        finally:
            await opensearch_service.delete_collection(col)

    async def test_scroll(self, opensearch_service):
        col = make_collection("os_scroll")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            result = await opensearch_service.scroll(col, FilterExpression(), limit=10)
            assert len(result.points) == 3
        finally:
            await opensearch_service.delete_collection(col)

    async def test_overwrite_payload(self, opensearch_service):
        col = make_collection("os_overwrite")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            update_filter = FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1"), FieldCondition(key="metadata.virtualRecordId", value="r1")]
            )
            await opensearch_service.overwrite_payload(
                col, {"metadata.status": "archived"}, update_filter
            )
        finally:
            await opensearch_service.delete_collection(col)


# ---------------------------------------------------------------------------
# get_collection_info — dimension
# ---------------------------------------------------------------------------

class TestOpenSearchCollectionInfo:
    async def test_points_count(self, opensearch_service):
        col = make_collection("os_info")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            info = await opensearch_service.get_collection_info(col)
            assert info.exists
            assert info.points_count == 3
            assert info.dense_dimension == DIM
        finally:
            await opensearch_service.delete_collection(col)


# ---------------------------------------------------------------------------
# force_merge and warmup
# ---------------------------------------------------------------------------

class TestOpenSearchForceMergeAndWarmup:
    async def test_force_merge_reduces_to_one_segment(self, opensearch_service):
        """After force_merge(max_segments=1), segment count reported by stats API must be 1."""
        col = make_collection("os_fm")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            # Index across two explicit refreshes to create at least two segments
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)
            await opensearch_service.upsert_points(col, sample_points("org2"))
            await _refresh(opensearch_service, col)

            await opensearch_service.force_merge(col, max_segments=1)

            stats = await opensearch_service.client.indices.stats(
                index=col, metric="segments"
            )
            seg_count = stats["_all"]["primaries"]["segments"]["count"]
            assert seg_count == 1, (
                f"Expected 1 segment after force_merge, got {seg_count}"
            )
        finally:
            await opensearch_service.delete_collection(col)

    async def test_warmup_does_not_raise(self, opensearch_service):
        col = make_collection("os_warmup")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)
            # warmup must complete without raising
            await opensearch_service.warmup(col)
        finally:
            await opensearch_service.delete_collection(col)

    async def test_force_merge_then_search_returns_correct_results(self, opensearch_service):
        """Search must work correctly after force_merge collapses to a single segment."""
        col = make_collection("os_fm_srch")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)
            await opensearch_service.force_merge(col, max_segments=1)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=3,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert len(results) > 0
            assert results[0].id == point_id("doc-python")
        finally:
            await opensearch_service.delete_collection(col)


# ---------------------------------------------------------------------------
# Quantization — verify 7-bit SQ encoder is written into the mapping and
# that search ranking is preserved under quantization
# ---------------------------------------------------------------------------

class TestOpenSearchQuantizedCollection:
    async def test_quantized_collection_mapping_contains_sq_encoder(self, opensearch_service):
        """The live OpenSearch mapping must contain the sq encoder after creation."""
        col = make_collection("os_sq_map")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            mapping = await opensearch_service.client.indices.get(index=col)
            props = mapping[col]["mappings"]["properties"]
            hnsw_params = props["dense_embedding"]["method"]["parameters"]
            assert "encoder" in hnsw_params, (
                "sq encoder block must be present in the live index mapping"
            )
            assert hnsw_params["encoder"]["name"] == "sq"
        finally:
            await opensearch_service.delete_collection(col)

    async def test_quantized_upsert_and_query_preserves_ranking(self, opensearch_service):
        """With 7-bit SQ active, the top-1 result must still be the closest vector."""
        col = make_collection("os_sq_rank")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            await opensearch_service.upsert_points(col, sample_points("org1"))
            await _refresh(opensearch_service, col)

            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=3,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert results[0].id == point_id("doc-python"), (
                "Quantization must not change the top-1 result for a clearly dominant vector"
            )
        finally:
            await opensearch_service.delete_collection(col)


# ---------------------------------------------------------------------------
# Upsert refresh behaviour — docs searchable immediately after upsert_points
# returns (no manual _refresh call required)
# ---------------------------------------------------------------------------

class TestOpenSearchUpsertRefreshBehavior:
    async def test_upsert_with_refresh_true_is_immediately_searchable(self, opensearch_service):
        """upsert_points(refresh=True) must make docs immediately searchable on return."""
        col = make_collection("os_rfsh")
        cfg = make_collection_config()
        try:
            await opensearch_service.create_collection(col, cfg)
            # refresh=True forces visibility without a manual _refresh helper call.
            await opensearch_service.upsert_points(col, sample_points("org1"), refresh=True)
            req = HybridSearchRequest(
                dense_query=make_dense([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                limit=3,
            )
            results = (await opensearch_service.query_nearest_points(col, [req]))[0]
            assert len(results) > 0, (
                "Documents must be searchable immediately after upsert_points(refresh=True)"
            )
        finally:
            await opensearch_service.delete_collection(col)
