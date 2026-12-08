"""Parametrized contract tests for IVectorDBService implementations.

Provider-specific behaviour (Qdrant MinShould, OpenSearch pipelines, Redis
FT.HYBRID) stays in the per-provider test modules.  This file covers the
shared interface contract that all three providers must honour.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_db.models import FilterExpression, VectorPoint

pytest.importorskip("qdrant_client", reason="qdrant_client not installed")


def _make_connected_qdrant():
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    svc = QdrantService(
        QdrantConfig("localhost", 6333, "", True, False, 180)
    )
    from tests.support.qdrant_writes import completed_client

    svc.client = completed_client()
    return svc


def _make_connected_opensearch():
    pytest.importorskip("opensearchpy", reason="opensearch-py not installed")
    from app.services.vector_db.opensearch.config import OpenSearchConfig
    from app.services.vector_db.opensearch.opensearch import OpenSearchService

    svc = OpenSearchService(OpenSearchConfig())
    svc.client = AsyncMock()
    return svc


def _make_connected_redis():
    pytest.importorskip("redis", reason="redis package not installed")
    from app.services.vector_db.redis.config import RedisVectorConfig
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    svc = RedisVectorService(RedisVectorConfig())
    mock_client = AsyncMock()
    mock_pipeline = MagicMock()
    mock_pipeline.execute_command = MagicMock()
    mock_pipeline.execute = AsyncMock(return_value=[b"OK"])
    mock_client.pipeline = MagicMock(return_value=mock_pipeline)
    svc.client = mock_client
    return svc


def _available_providers():
    providers = ["qdrant"]
    try:
        __import__("opensearchpy")
        providers.append("opensearch")
    except ImportError:
        pass
    try:
        __import__("redis")
        providers.append("redis")
    except ImportError:
        pass
    return providers


PROVIDER_FACTORIES = {
    "qdrant": _make_connected_qdrant,
    "opensearch": _make_connected_opensearch,
    "redis": _make_connected_redis,
}


@pytest.fixture(params=_available_providers())
def connected_service(request):
    return PROVIDER_FACTORIES[request.param]()


class TestDeletePointsContract:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self, connected_service):
        with pytest.raises(ValueError, match="empty"):
            await connected_service.delete_points("records", FilterExpression())


class TestSetPayloadContract:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self, connected_service):
        with pytest.raises(ValueError, match="empty"):
            await connected_service.set_payload(
                "records", {"connectorIds": ["c1"]}, FilterExpression()
            )

    @pytest.mark.asyncio
    async def test_top_level_membership_filter_not_prefixed(self, connected_service):
        expr = await connected_service.filter_collection(
            must={"connectorIds": ["conn-1"], "recordGroupIds": ["rg-1"]}
        )
        keys = {c.key for c in expr.must}
        assert "connectorIds" in keys
        assert "recordGroupIds" in keys
        assert "metadata.connectorIds" not in keys
        assert "metadata.recordGroupIds" not in keys


class TestContainerPermissionFilterContract:
    """The shape container-scoped search relies on: `must` AND at-least-one
    `should`.

    Every provider must mean the same thing by it. OpenSearch is the one that
    would silently disagree — its `minimum_should_match` defaults to 0 when a
    `must` clause is present, which turns every should clause into a scoring
    hint and matches the whole index.
    """

    @pytest.mark.asyncio
    async def test_must_and_should_survive_together(self, connected_service):
        expr = await connected_service.filter_collection(
            must={"orgId": "o1"},
            should={
                "connectorIds": ["c1"],
                "recordGroupIds": ["rg1"],
                "virtualRecordId": ["v1"],
            },
        )
        assert {c.key for c in expr.must} == {"metadata.orgId"}
        assert {c.key for c in expr.should} == {
            "connectorIds",
            "recordGroupIds",
            "metadata.virtualRecordId",
        }

    @pytest.mark.asyncio
    async def test_min_should_match_is_not_required(self, connected_service):
        """The retrieval path must not pass it — Redis raises on it even with
        no should clauses — so every provider has to be correct without it."""
        expr = await connected_service.filter_collection(
            must={"orgId": "o1"}, should={"connectorIds": ["c1"]}
        )
        assert expr.must and expr.should

    @pytest.mark.asyncio
    async def test_empty_list_is_a_condition_that_matches_nothing(self, connected_service) -> None:
        """An empty list stays a condition with no values. Dropping it would
        degenerate the filter to `orgId` alone and match every document in the
        org, in a search and in a delete alike."""
        expr = await connected_service.filter_collection(
            must={"orgId": "o1", "virtualRecordId": []}, should={"connectorIds": []}
        )
        assert [c.values for c in expr.must if c.key == "metadata.virtualRecordId"] == [[]]
        assert [c.values for c in expr.should] == [[]]

    @pytest.mark.asyncio
    async def test_none_is_still_no_condition(self, connected_service) -> None:
        # A None on a non-identifying field is still skipped; on virtualRecordId/blockId it now raises (test_blank_filter_values.py).
        expr = await connected_service.filter_collection(
            must={"orgId": "o1", "origin": None}
        )
        assert [c.key for c in expr.must] == ["metadata.orgId"]


class TestFilterCollectionContract:
    @pytest.mark.asyncio
    async def test_must_filter_builds_conditions(self, connected_service):
        expr = await connected_service.filter_collection(
            must={"orgId": "org-1", "virtualRecordId": "vr-1"}
        )
        assert len(expr.must) == 2

    @pytest.mark.asyncio
    async def test_invalid_mode_raises(self, connected_service):
        with pytest.raises(ValueError, match="Invalid mode"):
            await connected_service.filter_collection(filter_mode="bogus", orgId="x")


class TestUpsertPointsContract:
    @pytest.mark.asyncio
    async def test_upsert_delegates_to_client(self, connected_service, request):
        points = [
            VectorPoint(id="p1", dense_vector=[0.1, 0.2], payload={"page_content": "hi"})
        ]
        provider = request.node.callspec.id
        if provider == "opensearch":
            with patch(
                "app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk",
                new_callable=AsyncMock,
                return_value=(1, []),
            ):
                await connected_service.upsert_points("records", points)
        else:
            await connected_service.upsert_points("records", points)
        # Each provider calls its underlying client — just verify no exception


class TestServiceMetadataContract:
    def test_service_name_is_string(self, connected_service):
        assert isinstance(connected_service.get_service_name(), str)

    def test_capabilities_exposed(self, connected_service):
        caps = connected_service.get_capabilities()
        assert caps.supported_fusion_methods
