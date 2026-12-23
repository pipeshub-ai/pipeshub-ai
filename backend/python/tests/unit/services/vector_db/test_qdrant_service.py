"""
Unit tests for QdrantService (app/services/vector_db/qdrant/qdrant.py).

Tests cover:
- __init__: attribute initialization
- create / create_sync / create_async: factory methods (all delegate to async create)
- connect: client creation with gRPC config, ConfigurationService vs QdrantConfig
- disconnect: success, error, already disconnected
- get_service_name / get_service / get_service_client
- create_collection: default params, custom params, client not connected
- get_collection / get_collections / delete_collection: success, client not connected
- create_index: keyword type, other type, client not connected
- filter_collection: returns FilterExpression with correct conditions
- upsert_points: single batch, multi-batch, client not connected
- delete_points: success, client not connected
- query_nearest_points: success, client not connected
- scroll: success, client not connected
- overwrite_payload: success, client not connected
"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_db.errors import OrgRequired

pytest.importorskip("qdrant_client", reason="qdrant_client not installed")

from qdrant_client.http.models import (
    Batch,
    KeywordIndexParams,
)

from app.services.vector_db.qdrant.qdrant import QdrantService, _pending_storage_patches
from tests.support.qdrant_writes import completed_client
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.models import (
    CollectionConfig,
    DistanceMetric,
    FilterExpression,
    FilterMode,
    FieldCondition as GenericFieldCondition,
    FusionMethod,
    HybridSearchRequest,
    ScrollResult,
    SparseVector,
    VectorPoint,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def qdrant_config():
    return QdrantConfig(
        host="localhost",
        port=6333,
        api_key="test_key",
        prefer_grpc=True,
        https=False,
        timeout=180,
    )


@pytest.fixture
def service(qdrant_config):
    return QdrantService(qdrant_config)


@pytest.fixture
def connected_service(service):
    service.client = completed_client()
    return service


@pytest.fixture
def mock_config_service():
    from app.config.configuration_service import ConfigurationService
    cs = AsyncMock(spec=ConfigurationService)
    cs.get_config = AsyncMock(return_value={
        "host": "localhost",
        "port": 6333,
        "apiKey": "test_key",
    })
    return cs


# ---------------------------------------------------------------------------
# Capabilities — merged from test_qdrant_provider
# ---------------------------------------------------------------------------


class TestQdrantCapabilities:
    def test_qdrant_supports_sparse_vectors(self, service):
        caps = service.get_capabilities()
        assert caps.supports_sparse_vectors is True

    def test_qdrant_does_not_support_server_side_text_search(self, service):
        caps = service.get_capabilities()
        assert caps.supports_server_side_text_search is False

    def test_qdrant_supports_rrf(self, service):
        from app.services.vector_db.models import FusionMethod
        caps = service.get_capabilities()
        assert FusionMethod.RRF in caps.supported_fusion_methods


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestInit:
    def test_attributes(self, qdrant_config):
        svc = QdrantService(qdrant_config)
        assert svc.config_service is qdrant_config
        assert svc.client is None


# ---------------------------------------------------------------------------
# Factory methods
# ---------------------------------------------------------------------------


class TestCreate:
    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_create(self, mock_client_cls, qdrant_config):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        svc = await QdrantService.create(qdrant_config)
        assert svc.client is mock_client

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_create_sync_compat(self, mock_client_cls, qdrant_config):
        """create_sync is kept for backward compat and delegates to create."""
        mock_client_cls.return_value = MagicMock()
        svc = await QdrantService.create_sync(qdrant_config)
        assert svc.client is not None

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_create_async_compat(self, mock_client_cls, qdrant_config):
        """create_async is kept for backward compat and delegates to create."""
        mock_client_cls.return_value = MagicMock()
        svc = await QdrantService.create_async(qdrant_config)
        assert svc.client is not None

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_create_with_config_service(self, mock_client_cls, mock_config_service):
        mock_client_cls.return_value = MagicMock()
        svc = await QdrantService.create(mock_config_service)
        assert svc.client is not None


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------


class TestConnect:
    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_connect_with_qdrant_config(self, mock_client_cls, qdrant_config):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        svc = QdrantService(qdrant_config)
        await svc.connect()
        assert svc.client is mock_client
        mock_client_cls.assert_called_once()
        call_kwargs = mock_client_cls.call_args[1]
        assert call_kwargs["host"] == "localhost"
        assert call_kwargs["port"] == 6333
        assert call_kwargs["prefer_grpc"] is True

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_connect_passes_configured_grpc_port(self, mock_client_cls: MagicMock) -> None:
        svc = QdrantService(QdrantConfig(host="h", port=16333, grpc_port=16334))
        await svc.connect()
        assert mock_client_cls.call_args[1]["grpc_port"] == 16334

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_connect_with_config_service(self, mock_client_cls, mock_config_service):
        mock_client_cls.return_value = MagicMock()

        svc = QdrantService(mock_config_service)
        await svc.connect()
        assert svc.client is not None

    @pytest.mark.asyncio
    async def test_connect_no_config(self):
        from app.config.configuration_service import ConfigurationService
        mock_cs = MagicMock(spec=ConfigurationService)
        mock_cs.get_config = AsyncMock(return_value=None)
        svc = QdrantService(mock_cs)
        with pytest.raises(ValueError, match="Qdrant configuration not found"):
            await svc.connect()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_connect_exception(self, mock_client_cls, qdrant_config):
        mock_client_cls.side_effect = Exception("connection refused")
        svc = QdrantService(qdrant_config)
        with pytest.raises(Exception, match="connection refused"):
            await svc.connect()


# ---------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_success(self, connected_service):
        await connected_service.disconnect()
        assert connected_service.client is None

    @pytest.mark.asyncio
    async def test_disconnect_no_client(self, service):
        await service.disconnect()
        assert service.client is None

    @pytest.mark.asyncio
    async def test_disconnect_close_error(self, connected_service):
        connected_service.client.close.side_effect = Exception("close failed")
        await connected_service.disconnect()
        assert connected_service.client is None


# ---------------------------------------------------------------------------
# Per-event-loop clients
# ---------------------------------------------------------------------------


class TestPerLoopClients:
    """The grpc.aio transport binds to the loop that first uses it, so the
    service must hand out a separate AsyncQdrantClient per event loop (e.g.
    the main loop vs the indexing consumer's worker-thread loop)."""

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_distinct_client_per_event_loop(self, mock_client_cls, qdrant_config):
        mock_client_cls.side_effect = lambda **kwargs: MagicMock()

        svc = QdrantService(qdrant_config)
        await svc.connect()
        main_client = svc.client
        assert main_client is not None

        result = {}

        async def get_client():
            return svc.client

        def run_in_worker_loop():
            loop = asyncio.new_event_loop()
            try:
                result["client"] = loop.run_until_complete(get_client())
            finally:
                loop.close()

        thread = threading.Thread(target=run_in_worker_loop)
        thread.start()
        thread.join()

        assert result["client"] is not None
        assert result["client"] is not main_client

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_same_loop_reuses_cached_client(self, mock_client_cls, qdrant_config):
        mock_client_cls.side_effect = lambda **kwargs: MagicMock()

        svc = QdrantService(qdrant_config)
        await svc.connect()
        assert svc.client is svc.client
        assert mock_client_cls.call_count == 1

    @pytest.mark.asyncio
    @patch("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient")
    async def test_disconnect_closes_all_loop_clients(self, mock_client_cls, qdrant_config):
        clients = []

        def make_client(**kwargs):
            client = MagicMock()
            client.close = AsyncMock()
            clients.append(client)
            return client

        mock_client_cls.side_effect = make_client

        svc = QdrantService(qdrant_config)
        await svc.connect()

        async def touch_client():
            return svc.client

        def worker():
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(touch_client())
            finally:
                loop.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()

        assert len(clients) == 2
        await svc.disconnect()
        assert svc.client is None
        for client in clients:
            client.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# Service metadata
# ---------------------------------------------------------------------------


class TestServiceMetadata:
    def test_get_service_name(self, service):
        assert service.get_service_name() == "qdrant"

    def test_get_service(self, service):
        assert service.get_service() is service

    def test_get_service_client_none(self, service):
        assert service.get_service_client() is None

    def test_get_service_client_connected(self, connected_service):
        assert connected_service.get_service_client() is connected_service.client


# ---------------------------------------------------------------------------
# create_collection
# ---------------------------------------------------------------------------


class TestCreateCollection:
    @pytest.mark.asyncio
    async def test_create_collection_defaults(self, connected_service):
        await connected_service.create_collection()
        connected_service.client.create_collection.assert_awaited_once()
        call_kwargs = connected_service.client.create_collection.call_args
        assert call_kwargs[1]["collection_name"] == "records"

    @pytest.mark.asyncio
    async def test_create_collection_custom_name(self, connected_service):
        config = CollectionConfig(embedding_size=768)
        await connected_service.create_collection(
            collection_name="custom_col", config=config
        )
        call_kwargs = connected_service.client.create_collection.call_args
        assert call_kwargs[1]["collection_name"] == "custom_col"

    @pytest.mark.asyncio
    async def test_create_collection_with_config(self, connected_service):
        config = CollectionConfig(
            embedding_size=384,
            sparse_idf=True,
            distance_metric=DistanceMetric.L2,
        )
        await connected_service.create_collection(config=config)
        connected_service.client.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_collection_sets_small_wal(self, connected_service, monkeypatch) -> None:
        monkeypatch.delenv("QDRANT_WAL_CAPACITY_MB", raising=False)
        await connected_service.create_collection()
        wal = connected_service.client.create_collection.call_args[1]["wal_config"]
        assert wal.wal_capacity_mb == 32

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw, expected", [("128", 128), ("0", 32), ("abc", 32), ("5000", 32)])
    async def test_create_collection_wal_env(self, connected_service, monkeypatch, raw, expected) -> None:
        monkeypatch.setenv("QDRANT_WAL_CAPACITY_MB", raw)
        await connected_service.create_collection()
        wal = connected_service.client.create_collection.call_args[1]["wal_config"]
        assert wal.wal_capacity_mb == expected

    @pytest.mark.asyncio
    async def test_create_collection_runs_one_optimization_at_a_time(self, connected_service, monkeypatch) -> None:
        monkeypatch.delenv("QDRANT_MAX_SEGMENT_SIZE_KB", raising=False)
        await connected_service.create_collection()
        optimizers = connected_service.client.create_collection.call_args[1]["optimizers_config"]
        assert optimizers.max_optimization_threads == 1
        # Nothing else in the optimizer config moves: the segment target and cap, the rest is the server's.
        assert optimizers.model_dump(exclude_none=True) == {
            "default_segment_number": 8, "max_optimization_threads": 1, "max_segment_size": 300_000,
        }

    @pytest.mark.asyncio
    async def test_create_collection_caps_segments_as_the_operator_sets(self, connected_service, monkeypatch) -> None:
        monkeypatch.setenv("QDRANT_MAX_SEGMENT_SIZE_KB", "1000000")
        await connected_service.create_collection()
        assert connected_service.client.create_collection.call_args[1]["optimizers_config"].max_segment_size == 1_000_000

    @pytest.mark.asyncio
    async def test_create_collection_leaves_the_cap_to_qdrant_at_zero(self, connected_service, monkeypatch) -> None:
        monkeypatch.setenv("QDRANT_MAX_SEGMENT_SIZE_KB", "0")
        await connected_service.create_collection()
        assert connected_service.client.create_collection.call_args[1]["optimizers_config"].max_segment_size is None

    @pytest.mark.asyncio
    async def test_an_unusable_cap_falls_back_to_the_default(self, connected_service, monkeypatch) -> None:
        monkeypatch.setenv("QDRANT_MAX_SEGMENT_SIZE_KB", "lots")
        await connected_service.create_collection()
        assert connected_service.client.create_collection.call_args[1]["optimizers_config"].max_segment_size == 300_000

    @pytest.mark.asyncio
    async def test_a_new_collection_needs_no_optimizer_reconcile(self, connected_service, monkeypatch) -> None:
        monkeypatch.delenv("QDRANT_MAX_SEGMENT_SIZE_KB", raising=False)
        await connected_service.create_collection()
        optimizers = connected_service.client.create_collection.call_args[1]["optimizers_config"]
        info = SimpleNamespace(config=SimpleNamespace(optimizer_config=optimizers, params=None))
        fields = [p.field for p in _pending_storage_patches(info, CollectionConfig())]
        assert "optimizers.max_optimization_threads" not in fields and "optimizers.max_segment_size" not in fields

    @pytest.mark.asyncio
    async def test_create_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.create_collection()


# ---------------------------------------------------------------------------
# get_collection / get_collections / delete_collection
# ---------------------------------------------------------------------------


class TestCollectionOperations:
    @pytest.mark.asyncio
    async def test_get_collections(self, connected_service):
        connected_service.client.get_collections.return_value = ["col1", "col2"]
        result = await connected_service.get_collections()
        assert result == ["col1", "col2"]

    @pytest.mark.asyncio
    async def test_get_collections_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.get_collections()

    @pytest.mark.asyncio
    async def test_get_collection(self, connected_service):
        connected_service.client.get_collection.return_value = {"name": "col1"}
        result = await connected_service.get_collection("col1")
        assert result == {"name": "col1"}

    @pytest.mark.asyncio
    async def test_get_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.get_collection("col1")

    @pytest.mark.asyncio
    async def test_delete_collection(self, connected_service):
        await connected_service.delete_collection("col1")
        connected_service.client.delete_collection.assert_awaited_once_with("col1")

    @pytest.mark.asyncio
    async def test_delete_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.delete_collection("col1")


# ---------------------------------------------------------------------------
# create_index
# ---------------------------------------------------------------------------


class TestCreateIndex:
    @pytest.mark.asyncio
    async def test_create_keyword_index(self, connected_service):
        """KeywordIndexParams is auto-mocked when qdrant_client is absent;
        patch at the point of use to verify it was called."""
        from unittest.mock import patch, MagicMock as _MagicMock

        sentinel = _MagicMock(name="KeywordIndexParamsInstance")
        with patch(
            "app.services.vector_db.qdrant.qdrant.KeywordIndexParams",
            return_value=sentinel,
        ) as mock_kip:
            await connected_service.create_index("col", "field1", {"type": "keyword"})

            connected_service.client.create_payload_index.assert_awaited_once()
            mock_kip.assert_called_once()
            call_args = connected_service.client.create_payload_index.call_args[0]
            assert call_args[0] == "col"
            assert call_args[1] == "field1"
            assert call_args[2] is sentinel, (
                "create_index must pass a KeywordIndexParams instance"
            )

    @pytest.mark.asyncio
    async def test_create_non_keyword_index(self, connected_service):
        schema = {"type": "float"}
        await connected_service.create_index("col", "field1", schema)
        connected_service.client.create_payload_index.assert_awaited_once_with(
            "col", "field1", schema
        )

    @pytest.mark.asyncio
    async def test_create_integer_index(self, connected_service) -> None:
        from qdrant_client.http.models import PayloadSchemaType

        await connected_service.create_index("col", "field1", {"type": "integer"})
        connected_service.client.create_payload_index.assert_awaited_once_with("col", "field1", PayloadSchemaType.INTEGER)

    @pytest.mark.asyncio
    async def test_create_index_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.create_index("col", "field1", {"type": "keyword"})


# ---------------------------------------------------------------------------
# filter_collection (returns FilterExpression)
# ---------------------------------------------------------------------------


class TestFilterCollection:
    @pytest.mark.asyncio
    async def test_must_mode_default(self, connected_service):
        result = await connected_service.filter_collection(
            orgId="org1", status="active"
        )
        assert isinstance(result, FilterExpression)
        assert len(result.must) == 2

    @pytest.mark.asyncio
    async def test_should_mode(self, connected_service):
        result = await connected_service.filter_collection(
            filter_mode=FilterMode.SHOULD,
            department="IT", role="admin"
        )
        assert isinstance(result, FilterExpression)
        assert len(result.should) == 2

    @pytest.mark.asyncio
    async def test_must_not_mode(self, connected_service):
        result = await connected_service.filter_collection(
            filter_mode=FilterMode.MUST_NOT,
            status="deleted"
        )
        assert isinstance(result, FilterExpression)
        assert len(result.must_not) == 1

    @pytest.mark.asyncio
    async def test_string_mode_conversion(self, connected_service):
        result = await connected_service.filter_collection(
            filter_mode="should", department="IT"
        )
        assert isinstance(result, FilterExpression)
        assert result.should is not None

    @pytest.mark.asyncio
    async def test_invalid_string_mode(self, connected_service):
        with pytest.raises(ValueError, match="Invalid mode"):
            await connected_service.filter_collection(
                filter_mode="invalid_mode", field="value"
            )

    @pytest.mark.asyncio
    async def test_explicit_must_should_must_not(self, connected_service):
        result = await connected_service.filter_collection(
            must={"orgId": "123"},
            should={"department": "IT", "role": "admin"},
            must_not={"status": "deleted"},
        )
        assert len(result.must) == 1
        assert len(result.should) == 2
        assert len(result.must_not) == 1

    @pytest.mark.asyncio
    async def test_empty_filter(self, connected_service):
        result = await connected_service.filter_collection()
        assert isinstance(result, FilterExpression)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_list_values_use_match_any(self, connected_service):
        result = await connected_service.filter_collection(
            must={"roles": ["admin", "user"]}
        )
        assert len(result.must) == 1
        assert result.must[0].values == ["admin", "user"]

    @pytest.mark.asyncio
    async def test_none_values_ignored(self, connected_service):
        result = await connected_service.filter_collection(
            must={"orgId": "123", "nullField": None}
        )
        assert len(result.must) == 1

    @pytest.mark.asyncio
    async def test_not_connected(self, service):
        # filter_collection builds a FilterExpression without needing a connection
        result = await service.filter_collection(orgId="123")
        assert isinstance(result, FilterExpression)
        assert len(result.must) == 1


# ---------------------------------------------------------------------------
# upsert_points (accepts VectorPoint)
# ---------------------------------------------------------------------------


class TestUpsertPoints:
    @pytest.mark.asyncio
    async def test_single_batch(self, connected_service):
        points = [VectorPoint(id=str(i), dense_vector=[0.1] * 384, payload={}) for i in range(10)]
        await connected_service.upsert_points("col", points, batch_size=100)
        connected_service.client.upsert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multi_batch(self, connected_service):
        points = [VectorPoint(id=str(i), dense_vector=[0.1] * 384, payload={}) for i in range(25)]
        await connected_service.upsert_points("col", points, batch_size=10)
        assert connected_service.client.upsert.await_count == 3

    @pytest.mark.asyncio
    async def test_not_connected(self, service):
        points = [VectorPoint(id="1", dense_vector=[0.1], payload={})]
        with pytest.raises(RuntimeError, match="not connected"):
            await service.upsert_points("col", points)

    @pytest.mark.asyncio
    async def test_sends_one_column_batch_per_upsert(self, connected_service) -> None:
        points = [
            VectorPoint(
                id=f"id-{i}",
                dense_vector=[float(i)] * 4,
                sparse_vector=SparseVector(indices=[i, 100 + i], values=[1.0, 0.5]),
                payload={"n": i},
            )
            for i in range(3)
        ]
        await connected_service.upsert_points("col", points)

        batch = connected_service.client.upsert.await_args.kwargs["points"]
        assert isinstance(batch, Batch)
        assert batch.ids == ["id-0", "id-1", "id-2"]
        assert batch.vectors["dense"] == [[0.0] * 4, [1.0] * 4, [2.0] * 4]
        assert [v.indices for v in batch.vectors["sparse"]] == [[0, 100], [1, 101], [2, 102]]
        assert batch.payloads == [{"n": 0}, {"n": 1}, {"n": 2}]

    @pytest.mark.asyncio
    async def test_points_with_different_vectors_go_in_separate_batches(self, connected_service) -> None:
        sparse = SparseVector(indices=[1], values=[1.0])
        points = [
            VectorPoint(id="a", dense_vector=[0.1], sparse_vector=sparse, payload={}),
            VectorPoint(id="img", dense_vector=[0.2], payload={}),
            VectorPoint(id="b", dense_vector=[0.3], sparse_vector=sparse, payload={}),
        ]
        await connected_service.upsert_points("col", points)

        batches = [call.kwargs["points"] for call in connected_service.client.upsert.await_args_list]
        assert [b.ids for b in batches] == [["a", "b"], ["img"]]
        assert [sorted(b.vectors) for b in batches] == [["dense", "sparse"], ["dense"]]

    @pytest.mark.asyncio
    async def test_alternating_vector_sets_make_one_batch_per_set(self, connected_service) -> None:
        sparse = SparseVector(indices=[1], values=[1.0])
        points = []
        for i in range(250):
            points.append(VectorPoint(id=f"t{i}", dense_vector=[0.1], sparse_vector=sparse, payload={}))
            points.append(VectorPoint(id=f"i{i}", dense_vector=[0.2], payload={}))
        await connected_service.upsert_points("col", points)

        batches = [call.kwargs["points"] for call in connected_service.client.upsert.await_args_list]
        assert [len(b.ids) for b in batches] == [250, 250]
        assert batches[0].ids == [f"t{i}" for i in range(250)]

    def test_a_repeated_id_keeps_the_later_write_last(self) -> None:
        from app.services.vector_db.qdrant.utils import QdrantUtils

        sparse = SparseVector(indices=[1], values=[1.0])
        points = [
            VectorPoint(id="x", dense_vector=[0.1], sparse_vector=sparse, payload={"v": 1}),
            VectorPoint(id="y", dense_vector=[0.2], payload={}),
            VectorPoint(id="x", dense_vector=[0.3], sparse_vector=sparse, payload={"v": 2}),
        ]
        batches = QdrantUtils.vector_points_to_batches(points)
        assert [b.ids for b in batches] == [["x"], ["y"], ["x"]]
        assert batches[-1].payloads == [{"v": 2}]


@pytest.mark.asyncio
async def test_batches_store_the_same_points_as_point_structs() -> None:
    """The Batch form is a transport change only: a real (in-memory) Qdrant
    ends up with the same ids, dense and sparse vectors and payloads."""
    from qdrant_client import AsyncQdrantClient
    from qdrant_client.http import models as qm

    from app.services.vector_db.qdrant.utils import QdrantUtils

    client = AsyncQdrantClient(location=":memory:")
    await client.create_collection(
        "col",
        vectors_config={"dense": qm.VectorParams(size=3, distance=qm.Distance.COSINE)},
        sparse_vectors_config={"sparse": qm.SparseVectorParams()},
    )
    ids = ["5c6f2f6e-3f0c-4a51-9a39-6d0f6e1b8a01", "5c6f2f6e-3f0c-4a51-9a39-6d0f6e1b8a02"]
    points = [
        VectorPoint(
            id=ids[0], dense_vector=[1.0, 0.0, 0.0],
            sparse_vector=SparseVector(indices=[3, 9], values=[0.5, 1.5]), payload={"k": "a"},
        ),
        VectorPoint(id=ids[1], dense_vector=[0.0, 1.0, 0.0], payload={"k": "image"}),
    ]
    for batch in QdrantUtils.vector_points_to_batches(points):
        await client.upsert("col", points=batch)

    stored = {p.id: p for p in await client.retrieve("col", ids=ids, with_vectors=True)}
    assert stored[ids[0]].payload == {"k": "a"}
    assert stored[ids[0]].vector["dense"] == pytest.approx([1.0, 0.0, 0.0])
    assert stored[ids[0]].vector["sparse"].indices == [3, 9]
    assert stored[ids[0]].vector["sparse"].values == pytest.approx([0.5, 1.5])
    assert stored[ids[1]].payload == {"k": "image"}
    assert "sparse" not in stored[ids[1]].vector


# ---------------------------------------------------------------------------
# delete_points (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestDeletePoints:
    @pytest.mark.asyncio
    async def test_delete_points_success(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        await connected_service.delete_points("col", filter_expr)
        connected_service.client.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_points_not_connected(self, service):
        # Use a non-empty filter so the empty-filter guard doesn't fire first
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        with pytest.raises(RuntimeError, match="not connected"):
            await service.delete_points("col", filter_expr)


# ---------------------------------------------------------------------------
# query_nearest_points (accepts HybridSearchRequest)
# ---------------------------------------------------------------------------


class TestQueryNearestPoints:
    @pytest.mark.asyncio
    async def test_query_success(self, connected_service):
        dense_hit = MagicMock(id="p1", score=0.95)
        sparse_hit = MagicMock(id="p1", score=3.2)
        connected_service.client.query_batch_points.return_value = [
            MagicMock(points=[dense_hit]), MagicMock(points=[sparse_hit]),
        ]
        stored = MagicMock(id="p1", payload={"metadata": {"orgId": "org1"}, "page_content": "hello"})
        connected_service.client.retrieve.return_value = [stored]

        request = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            sparse_query=SparseVector(indices=[0, 1], values=[1.0, 0.5]),
            limit=10,
            fusion_method=FusionMethod.RRF,
        )
        result = await connected_service.query_nearest_points("col", [request])
        assert len(result) == 1
        assert len(result[0]) == 1
        assert result[0][0].id == "p1"
        # First in both legs: 1/2 + 1/2, the RRF score Qdrant gives.
        assert result[0][0].score == 1.0
        assert result[0][0].payload == {"metadata": {"orgId": "org1"}, "page_content": "hello"}
        legs = connected_service.client.query_batch_points.call_args.kwargs["requests"]
        assert [leg.using for leg in legs] == ["dense", "sparse"]

    @pytest.mark.asyncio
    async def test_query_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.query_nearest_points("col", [])


# ---------------------------------------------------------------------------
# scroll (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestScroll:
    @pytest.mark.asyncio
    async def test_scroll_success(self, connected_service):
        filter_expr = FilterExpression()
        connected_service.client.scroll.return_value = ([], None)
        result = await connected_service.scroll("col", filter_expr, 100)
        assert isinstance(result, ScrollResult)
        connected_service.client.scroll.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scroll_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.scroll("col", FilterExpression(), 100)


# ---------------------------------------------------------------------------
# overwrite_payload (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestOverwritePayload:
    @pytest.mark.asyncio
    async def test_overwrite_payload_success(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        await connected_service.overwrite_payload("col", {"key": "val"}, filter_expr)
        connected_service.client.overwrite_payload.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_filter_raises(self, connected_service):
        """On Qdrant this replaces the payload, so an unfiltered call would strip
        page_content from every point in the collection."""
        with pytest.raises(ValueError, match="empty filter"):
            await connected_service.overwrite_payload("col", {"k": "v"}, FilterExpression())
        connected_service.client.overwrite_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_overwrite_payload_passes_filter(self, connected_service):
        """Regression: overwrite_payload must forward the converted filter to
        the Qdrant client, not discard it and match all points.

        Because qdrant_client is auto-mocked in the test environment we patch
        FilterSelector at the point of use so we can verify it was called.
        """
        from unittest.mock import patch, MagicMock as _MagicMock

        sentinel = _MagicMock(name="FilterSelectorInstance")
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )

        with patch(
            "app.services.vector_db.qdrant.qdrant.FilterSelector",
            return_value=sentinel,
        ) as mock_fs:
            await connected_service.overwrite_payload("col", {"status": "new"}, filter_expr)

            # FilterSelector must have been called (not bypassed)
            mock_fs.assert_called_once()
            # The filter kwarg must be present and non-None
            _, call_kw = mock_fs.call_args
            assert call_kw.get("filter") is not None, (
                "FilterSelector must be constructed with filter=<non-None>"
            )

        # The sentinel instance must have been forwarded to the Qdrant client
        call_kw_client = connected_service.client.overwrite_payload.call_args.kwargs
        assert call_kw_client.get("points") is sentinel, (
            "overwrite_payload must pass FilterSelector(filter=...) as `points`, "
            "not discard it and match all points"
        )

    @pytest.mark.asyncio
    async def test_overwrite_payload_not_connected(self, service):
        with pytest.raises(RuntimeError, match="not connected"):
            await service.overwrite_payload(
                "col",
                {},
                FilterExpression(
                    must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
                ),
            )


class TestSetPayload:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self, connected_service):
        with pytest.raises(ValueError, match="empty filter"):
            await connected_service.set_payload(
                "col", {"connectorIds": ["c1"]}, FilterExpression()
            )
        connected_service.client.set_payload.assert_not_awaited()
        connected_service.client.overwrite_payload.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_merges_via_client_set_payload(self, connected_service):
        from unittest.mock import MagicMock as _MagicMock

        sentinel = _MagicMock(name="FilterSelectorInstance")
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        payload = {"connectorIds": ["c1"], "recordGroupIds": ["g1"]}

        with patch(
            "app.services.vector_db.qdrant.qdrant.FilterSelector",
            return_value=sentinel,
        ):
            await connected_service.set_payload("col", payload, filter_expr)

        connected_service.client.set_payload.assert_awaited_once()
        connected_service.client.overwrite_payload.assert_not_awaited()
        call_kw = connected_service.client.set_payload.call_args.kwargs
        assert call_kw["collection_name"] == "col"
        assert call_kw["payload"] == payload
        assert call_kw["points"] is sentinel

    @pytest.mark.asyncio
    async def test_a_dotted_key_is_merged_into_the_object_it_names(self, connected_service) -> None:
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await connected_service.set_payload("col", {"connectorIds": ["c1"], "metadata.unitKind": "symbol"}, filter_expr)

        calls = [c.kwargs for c in connected_service.client.set_payload.call_args_list]
        assert [(c["key"], c["payload"]) for c in calls] == [(None, {"connectorIds": ["c1"]}), ("metadata", {"unitKind": "symbol"})]

    @pytest.mark.asyncio
    async def test_not_connected(self, service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        with pytest.raises(RuntimeError, match="not connected"):
            await service.set_payload("col", {"connectorIds": ["c1"]}, filter_expr)

    @staticmethod
    def _written(sent_filter, stored: dict[int, dict]) -> set[int]:
        """The points a write with *sent_filter* would touch, judged by qdrant-client's local engine over *stored* payloads."""
        from qdrant_client import QdrantClient
        from qdrant_client.http.models import Distance, PointStruct, VectorParams

        local = QdrantClient(":memory:")
        local.create_collection("col", vectors_config=VectorParams(size=1, distance=Distance.COSINE))
        local.upsert("col", [PointStruct(id=i, vector=[1.0], payload=p) for i, p in stored.items()])
        points, _ = local.scroll("col", scroll_filter=sent_filter, limit=100)
        return {p.id for p in points}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "stored_arrays", "expected"),
        [
            # An uploaded file's membership: one connector, no groups.
            (
                {"connectorIds": ["c1"], "recordGroupIds": [], "rootRecordGroupIds": []},
                {
                    1: {"connectorIds": ["c1"], "recordGroupIds": [], "rootRecordGroupIds": []},  # holds it
                    2: {"connectorIds": ["c1"]},  # empty arrays absent: read alike by every filter
                    3: {"connectorIds": ["c1", "c2"], "recordGroupIds": [], "rootRecordGroupIds": []},  # a connector too many
                    4: {"connectorIds": [], "recordGroupIds": [], "rootRecordGroupIds": []},  # one missing
                    5: {"connectorIds": ["c1"], "recordGroupIds": ["g1"], "rootRecordGroupIds": []},  # a stale group
                    6: {"connectorIds": ["c1", "c1"], "recordGroupIds": [], "rootRecordGroupIds": []},  # a repeat: counts read 2
                    7: {"connectorIds": ["c1"], "recordGroupIds": None, "rootRecordGroupIds": None},  # null: empty to every filter
                },
                {3, 4, 5, 6},
            ),
            # Clearing a record's membership: points already empty (or absent, or null) are left out.
            (
                {"connectorIds": [], "recordGroupIds": [], "rootRecordGroupIds": []},
                {
                    1: {"connectorIds": [], "recordGroupIds": [], "rootRecordGroupIds": []},
                    2: {},
                    3: {"connectorIds": ["c1"]},
                    4: {"connectorIds": None, "recordGroupIds": ["g1"]},
                },
                {3, 4},
            ),
            (
                {"connectorIds": ["c1"], "recordGroupIds": ["g1", "g2"]},
                {
                    1: {"connectorIds": ["c1"], "recordGroupIds": ["g2", "g1"]},  # order aside, it holds them
                    2: {"connectorIds": ["c1"], "recordGroupIds": ["g1"]},
                    3: {"connectorIds": ["c1"], "recordGroupIds": ["g1", "g2", "g3"]},
                    4: {"recordGroupIds": ["g1", "g2"]},
                },
                {2, 3, 4},
            ),
            # Not only the membership arrays: written as before, to every point the filter names.
            ({"connectorIds": ["c1"], "scopeStamp": "s"}, {1: {"connectorIds": ["c1"], "scopeStamp": "s"}, 2: {}}, {1, 2}),
        ],
    )
    async def test_a_membership_write_leaves_out_the_points_that_already_hold_it(
        self, connected_service, payload, stored_arrays, expected,
    ) -> None:
        """A resync that changes nothing must touch no point: Qdrant copies every point a payload write matches into the
        appendable segment, which on a large file held the update queue past every other write's wait timeout."""
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await connected_service.set_payload("col", payload, filter_expr)

        sent = connected_service.client.set_payload.await_args.kwargs["points"].filter
        file = {"metadata": {"orgId": "o1", "virtualRecordId": "vr-1"}}
        stored = {i: {**file, **arrays} for i, arrays in stored_arrays.items()}
        stored[99] = {"metadata": {"orgId": "o1", "virtualRecordId": "vr-2"}}  # another record: never written
        assert self._written(sent, stored) == expected

    @pytest.mark.asyncio
    async def test_a_dotted_key_beside_the_membership_arrays_is_written_to_every_point(self, connected_service) -> None:
        """The arrays and a dotted key go out as two writes: the arrays skip the points that hold them, the dotted key skips none."""
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await connected_service.set_payload("col", {"connectorIds": ["c1"], "metadata.unitKind": "k"}, filter_expr)

        sent = {c.kwargs["key"]: c.kwargs for c in connected_service.client.set_payload.await_args_list}
        assert sent[None]["payload"] == {"connectorIds": ["c1"]}
        assert sent["metadata"]["payload"] == {"unitKind": "k"}
        file = {"metadata": {"orgId": "o1", "virtualRecordId": "vr-1"}}
        stored = {1: {**file, "connectorIds": ["c1"]}, 2: {**file, "connectorIds": ["c2"]}}
        assert self._written(sent[None]["points"].filter, stored) == {2}
        assert self._written(sent["metadata"]["points"].filter, stored) == {1, 2}


# ===========================================================================
# Phase 2 regression: data safety, 404 discrimination, config
# ===========================================================================

class TestDeletePointsEmptyFilterGuard:
    @pytest.mark.asyncio
    async def test_empty_filter_raises_value_error(self, connected_service):
        """delete_points with an empty FilterExpression must raise ValueError.

        This prevents accidental full-collection wipe when the caller builds an
        empty filter due to a bug or missing context.
        """
        with pytest.raises(ValueError, match="empty filter"):
            await connected_service.delete_points("col", FilterExpression())

    @pytest.mark.asyncio
    async def test_non_empty_filter_does_not_raise(self, connected_service):
        """delete_points with a non-empty filter must proceed normally."""
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        # Must not raise
        await connected_service.delete_points("col", filter_expr)
        connected_service.client.delete.assert_awaited_once()


class TestCollectionExistsDiscriminates404:
    @pytest.mark.asyncio
    async def test_404_returns_false(self, connected_service):
        """collection_exists returns False for NotFoundError (404)."""
        from qdrant_client.http.exceptions import UnexpectedResponse  # type: ignore
        exc = UnexpectedResponse(status_code=404, reason_phrase="Not Found", content=b"", headers={})
        connected_service.client.get_collection = AsyncMock(side_effect=exc)
        result = await connected_service.collection_exists("nonexistent")
        assert result is False

    @pytest.mark.asyncio
    async def test_outage_reraises(self, connected_service):
        """collection_exists re-raises connectivity errors (not a 404)."""
        connected_service.client.get_collection = AsyncMock(
            side_effect=ConnectionError("cluster unreachable")
        )
        with pytest.raises(ConnectionError):
            await connected_service.collection_exists("some_col")

    @pytest.mark.asyncio
    async def test_404_get_collection_info_returns_not_exists(self, connected_service):
        """get_collection_info returns exists=False on 404."""
        from qdrant_client.http.exceptions import UnexpectedResponse  # type: ignore
        exc = UnexpectedResponse(status_code=404, reason_phrase="Not Found", content=b"", headers={})
        connected_service.client.get_collection = AsyncMock(side_effect=exc)
        info = await connected_service.get_collection_info("nonexistent")
        assert info.exists is False

    @pytest.mark.asyncio
    async def test_outage_get_collection_info_reraises(self, connected_service):
        """get_collection_info re-raises non-404 errors."""
        connected_service.client.get_collection = AsyncMock(
            side_effect=TimeoutError("timeout")
        )
        with pytest.raises(TimeoutError):
            await connected_service.get_collection_info("some_col")


class TestQdrantConfig:
    def test_api_key_naming_round_trip_apikey(self):
        """QdrantConfig.from_dict accepts 'apiKey' (Node.js style)."""
        cfg = QdrantConfig.from_dict({"host": "h", "port": 6333, "apiKey": "secret"})
        assert cfg.api_key == "secret"

    def test_api_key_naming_round_trip_snake(self):
        """QdrantConfig.from_dict accepts 'api_key' (snake_case)."""
        cfg = QdrantConfig.from_dict({"host": "h", "port": 6333, "api_key": "mykey"})
        assert cfg.api_key == "mykey"

    def test_port_defaults_to_6333(self):
        """Port defaults to 6333 when not specified."""
        cfg = QdrantConfig.from_dict({"host": "h"})
        assert cfg.port == 6333

    def test_https_defaults_false(self):
        cfg = QdrantConfig.from_dict({"host": "h"})
        assert cfg.https is False

    def test_prefer_grpc_defaults_true(self):
        cfg = QdrantConfig.from_dict({"host": "h"})
        assert cfg.prefer_grpc is True



class TestUpdatePayloadByIds:
    @pytest.mark.asyncio
    async def test_sets_payload_on_the_listed_points_by_id_filter(self, connected_service) -> None:
        """A plain id list makes Qdrant 404 the whole call when one id is
        missing; the interface says missing ids are ignored."""
        await connected_service.update_payload_by_ids("entities", ["p1", "p2"], {"connectorIds": ["c1"]}, org_id="o1")

        kwargs = connected_service.client.set_payload.await_args.kwargs
        assert kwargs["collection_name"] == "entities"
        assert kwargs["payload"] == {"connectorIds": ["c1"]}
        assert kwargs["wait"] is True
        by_id, by_org = kwargs["points"].filter.must
        assert by_id.has_id == ["p1", "p2"]
        assert (by_org.key, by_org.match.value) == ("metadata.orgId", "o1")

    @pytest.mark.asyncio
    async def test_a_dotted_metadata_key_merges_into_the_metadata_object(self, connected_service) -> None:
        """Qdrant takes ``metadata.recordType`` literally, as a new top-level key no filter reads."""
        await connected_service.update_payload_by_ids(
            "entities", ["p1"], {"connectorIds": ["c1"], "metadata.recordType": "PROJECT"}, org_id="o1",
        )

        top, nested = [call.kwargs for call in connected_service.client.set_payload.await_args_list]
        assert top["payload"] == {"connectorIds": ["c1"]} and top.get("key") is None
        assert nested["payload"] == {"recordType": "PROJECT"} and nested["key"] == "metadata"
        assert nested["points"].filter.must[0].has_id == ["p1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises(self, connected_service, org) -> None:
        with pytest.raises(OrgRequired):
            await connected_service.update_payload_by_ids("entities", ["p1"], {"x": 1}, org_id=org)
        connected_service.client.set_payload.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service):
        await connected_service.update_payload_by_ids("entities", [], {"x": 1}, org_id="o1")
        connected_service.client.set_payload.assert_not_called()


class TestUpdatePayloadsByIdsFence:
    @pytest.mark.asyncio
    async def test_without_a_fence_it_sends_what_update_payload_by_ids_sends(self, connected_service) -> None:
        await connected_service.update_payload_by_ids("entities", ["p1", "p2"], {"connectorIds": ["c1"]}, org_id="o1")
        single = connected_service.client.set_payload.await_args.kwargs
        connected_service.client.set_payload.reset_mock()
        await connected_service.update_payloads_by_ids("entities", {"p1": {"connectorIds": ["c1"]}, "p2": {"connectorIds": ["c1"]}}, org_id="o1")
        assert connected_service.client.set_payload.await_args.kwargs == single
        connected_service.client.batch_update_points.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_fence_makes_each_point_a_conditional_operation_pinned_to_the_org(self, connected_service) -> None:
        await connected_service.update_payloads_by_ids("entities", {"p1": {"a": 1}, "p2": {"a": 2}}, org_id="o1", fence=7)
        kwargs = connected_service.client.batch_update_points.await_args.kwargs
        assert kwargs["wait"] is True
        ops = [o.set_payload for o in kwargs["update_operations"]]
        assert [o.payload for o in ops] == [{"a": 1, "scopeFence": 7}, {"a": 2, "scopeFence": 7}]
        for op, point_id in zip(ops, ["p1", "p2"]):
            by_id, by_org = op.filter.must
            assert by_id.has_id == [point_id] and (by_org.key, by_org.match.value) == ("metadata.orgId", "o1")
            (newer,) = op.filter.must_not
            assert (newer.key, newer.range.gt) == ("scopeFence", 7)
        connected_service.client.set_payload.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises_with_a_fence(self, connected_service, org) -> None:
        with pytest.raises(OrgRequired):
            await connected_service.update_payloads_by_ids("entities", {"p1": {"x": 1}}, org_id=org, fence=7)
        connected_service.client.batch_update_points.assert_not_called()


class TestRetrievePoints:
    @pytest.mark.asyncio
    async def test_retrieves_by_id_without_vectors(self, connected_service):
        connected_service.client.retrieve.return_value = [
            MagicMock(id="p1", payload={"metadata": {"entityId": "e1"}}),
            MagicMock(id="p2", payload=None),
        ]

        points = await connected_service.retrieve_points("entities", ["p1", "p2", "p3"])

        connected_service.client.retrieve.assert_awaited_once_with(
            collection_name="entities", ids=["p1", "p2", "p3"],
            with_payload=True, with_vectors=False,
        )
        assert [(p.id, p.payload) for p in points] == [
            ("p1", {"metadata": {"entityId": "e1"}}), ("p2", {}),
        ]

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service):
        assert await connected_service.retrieve_points("entities", []) == []
        connected_service.client.retrieve.assert_not_called()


class TestDeletesAndUpdatesNeedAnOrg:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["delete_points", "set_payload", "overwrite_payload"])
    async def test_a_filter_without_an_org_raises_before_any_call(self, connected_service, method) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        no_org = FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        blank = FilterExpression(must=[
            FieldCondition(key="metadata.orgId", value=" "), FieldCondition(key="metadata.virtualRecordId", value="vr-1"),
        ])
        several = FilterExpression(must=[
            FieldCondition(key="metadata.orgId", values=["o1", "o2"]), FieldCondition(key="metadata.virtualRecordId", value="vr-1"),
        ])
        for filt in (no_org, blank, several):
            call = (
                connected_service.delete_points("col", filt) if method == "delete_points"
                else getattr(connected_service, method)("col", {"x": 1}, filt)
            )
            with pytest.raises(OrgRequired):
                await call


    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [
        {"metadata": {"orgId": "o2"}}, {"metadata.orgId": "o2"}, {"metadata_orgId": "o2"},
    ])
    async def test_a_payload_that_names_an_org_is_refused(self, connected_service, payload) -> None:
        """A merge must not move points to another org, in any spelling of the field."""
        from app.services.vector_db.errors import OrgMismatch
        from app.services.vector_db.models import FieldCondition, FilterExpression

        flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        with pytest.raises(OrgMismatch):
            await connected_service.set_payload("col", payload, flt)
        with pytest.raises(OrgMismatch):
            await connected_service.update_payload_by_ids("col", ["p1"], payload, org_id="o1")
        with pytest.raises(OrgMismatch):                      # an overwrite may carry the org only if it is the same one
            await connected_service.overwrite_payload("col", payload, flt)

    @pytest.mark.asyncio
    async def test_an_overwrite_that_keeps_the_org_is_allowed(self, connected_service) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        await connected_service.overwrite_payload("col", {"page_content": "t", "metadata": {"orgId": "o1", "virtualRecordId": "vr-1"}}, flt)


class TestExistingPointIds:
    @pytest.mark.asyncio
    async def test_asks_for_neither_payload_nor_vector(self, connected_service) -> None:
        connected_service.client.retrieve.return_value = [MagicMock(id="p1"), MagicMock(id="p3")]

        found = await connected_service.existing_point_ids("records", ["p1", "p2", "p3"])

        assert found == {"p1", "p3"}
        connected_service.client.retrieve.assert_awaited_once_with(
            collection_name="records", ids=["p1", "p2", "p3"], with_payload=False, with_vectors=False,
        )

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service) -> None:
        assert await connected_service.existing_point_ids("records", []) == set()
        connected_service.client.retrieve.assert_not_called()
