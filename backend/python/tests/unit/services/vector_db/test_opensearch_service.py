"""
Unit tests for OpenSearchService (app/services/vector_db/opensearch/opensearch.py).

Tests cover:
- __init__: attribute initialization
- create: factory method
- connect: client creation with OpenSearchConfig vs ConfigurationService
- disconnect: success, error, already disconnected, async client
- get_service_name / get_service / get_service_client
- create_collection: default params, custom params, pipeline creation, client not connected
- get_collection / get_collections / delete_collection: success, client not connected
- create_index: keyword type, text type, client not connected
- filter_collection: returns FilterExpression with correct conditions
- upsert_points: bulk call, errors, client not connected
- delete_points: success, client not connected
- query_nearest_points: hybrid query, fallback without pipeline, client not connected
- scroll: success, pagination, client not connected
- overwrite_payload: success, client not connected
"""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_db.errors import OrgRequired

pytest.importorskip("opensearchpy", reason="opensearch-py not installed")

from app.services.vector_db.opensearch.opensearch import (
    _FENCED_MERGE_IF_ORG_SCRIPT,
    _MERGE_IF_ORG_SCRIPT,
    OpenSearchService,
)
from app.services.vector_db.opensearch.config import OpenSearchConfig
from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.models import (
    CollectionConfig,
    DistanceMetric,
    FieldCondition,
    FieldCondition as GenericFieldCondition,
    FilterExpression,
    FilterMode,
    FusionMethod,
    HybridSearchRequest,
    SparseVector,
    VectorPoint,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def os_config():
    return OpenSearchConfig(
        host="localhost",
        port=9200,
        username="admin",
        password="admin",
        use_ssl=False,
        verify_certs=False,
        ssl_show_warn=False,
        timeout=300,
    )


@pytest.fixture
def service(os_config):
    return OpenSearchService(os_config)


@pytest.fixture
def async_service(os_config):
    return OpenSearchService(os_config)


def _settings(interval: str | None, *, default: str | None = None) -> dict:
    """An indices.get_settings answer for one index (``default`` is what the cluster reports when unset)."""
    body: dict = {"settings": {"index": {"refresh_interval": interval} if interval else {}}}
    if default:
        body["defaults"] = {"index": {"refresh_interval": default}}
    return {"any-idx": body}


@pytest.fixture
def connected_service(service):
    client = AsyncMock()
    client.indices = AsyncMock()
    client.indices.get_settings = AsyncMock(return_value=_settings("30s"))
    client.indices.exists = AsyncMock(return_value=False)
    client.indices.create = AsyncMock(return_value={"acknowledged": True})
    client.indices.delete = AsyncMock(return_value={"acknowledged": True})
    client.indices.get = AsyncMock(return_value={
        "records": {
            "mappings": {
                "properties": {
                    "dense_embedding": {"dimension": 1024}
                }
            }
        }
    })
    client.transport = AsyncMock()
    client.transport.perform_request = AsyncMock(return_value={"acknowledged": True})
    client.search = AsyncMock(return_value={"hits": {"hits": []}})
    client.delete_by_query = AsyncMock(return_value={})
    client.update_by_query = AsyncMock(return_value={})
    client.count = AsyncMock(return_value={"count": 0})
    service.client = client
    return service


@pytest.fixture
def mock_config_service():
    from app.config.configuration_service import ConfigurationService

    cs = AsyncMock(spec=ConfigurationService)
    cs.get_config = AsyncMock(return_value={
        "host": "localhost",
        "port": 9200,
        "username": "admin",
        "password": "admin",
        "useSsl": False,
        "verifyCerts": False,
        "timeout": 300,
    })
    return cs


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestInit:
    def test_attributes(self, os_config):
        svc = OpenSearchService(os_config)
        assert svc.config_service is os_config
        assert svc.client is None

    def test_async_flag(self, os_config):
        # Always async now; is_async param removed
        svc = OpenSearchService(os_config)
        assert svc.client is None


# ---------------------------------------------------------------------------
# Factory method
# ---------------------------------------------------------------------------


class TestCreate:
    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_create_async(self, mock_client_cls, os_config):
        mock_client = AsyncMock()
        mock_client.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.return_value = mock_client

        svc = await OpenSearchService.create(os_config)
        # connect() only parses config; client created lazily on first use
        assert svc._cfg is not None
        mock_client_cls.assert_not_called()
        # Trigger lazy init
        await svc._ensure_client()
        assert svc.client is mock_client

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_create_with_config_service(self, mock_client_cls, mock_config_service):
        mock_client = AsyncMock()
        mock_client.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.return_value = mock_client

        svc = await OpenSearchService.create(mock_config_service)
        assert svc._cfg is not None
        await svc._ensure_client()
        assert svc.client is mock_client


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------


class TestConnect:
    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_connect_async_with_opensearch_config(self, mock_client_cls, os_config):
        mock_client = AsyncMock()
        mock_client.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.return_value = mock_client

        svc = OpenSearchService(os_config)
        await svc.connect()
        # connect() parses config only; client created on first use
        assert svc._cfg is not None
        mock_client_cls.assert_not_called()
        # Trigger lazy init and verify client construction args
        await svc._ensure_client()
        assert svc.client is mock_client
        mock_client_cls.assert_called_once()
        call_kwargs = mock_client_cls.call_args[1]
        assert call_kwargs["hosts"] == [{"host": "localhost", "port": 9200}]
        assert call_kwargs["http_auth"] == ("admin", "admin")

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_connect_with_config_service(self, mock_client_cls, mock_config_service):
        mock_client = AsyncMock()
        mock_client.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.return_value = mock_client

        svc = OpenSearchService(mock_config_service)
        await svc.connect()
        assert svc._cfg is not None
        await svc._ensure_client()
        assert svc.client is mock_client

    @pytest.mark.asyncio
    async def test_connect_no_config(self):
        from app.config.configuration_service import ConfigurationService
        mock_cs = MagicMock(spec=ConfigurationService)
        mock_cs.get_config = AsyncMock(return_value=None)
        svc = OpenSearchService(mock_cs)
        with pytest.raises(ValueError, match="OpenSearch configuration not found"):
            await svc.connect()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_connect_exception(self, mock_client_cls, os_config):
        bad = AsyncMock()
        bad.info = AsyncMock(side_effect=Exception("connection refused"))
        good = AsyncMock()
        good.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.side_effect = [bad, good]
        svc = OpenSearchService(os_config)
        await svc.connect()
        with pytest.raises(Exception, match="connection refused"):
            await svc._ensure_client()
        # The failed client is closed and never served again; the next call gets a fresh one.
        bad.close.assert_awaited_once()
        assert await svc._ensure_client() is good


# ---------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_sync_success(self, connected_service):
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

    @pytest.mark.asyncio
    async def test_disconnect_async_client(self, service):
        from opensearchpy import AsyncOpenSearch
        mock_client = AsyncMock(spec=AsyncOpenSearch)
        service.client = mock_client
        await service.disconnect()
        mock_client.close.assert_awaited_once()
        assert service.client is None


def _recording_os_client() -> MagicMock:
    """A client whose close() records the event loop it ran on."""
    client = MagicMock()
    client.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
    client.closed_on = None

    async def close() -> None:
        client.closed_on = asyncio.get_running_loop()

    client.close = close
    return client


class TestPerLoopClients:
    """One service is shared by the server loop and each consumer's worker loop."""

    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    def test_each_loop_gets_its_own_client_checked_once(self, mock_client_cls, os_config) -> None:
        mock_client_cls.side_effect = lambda **_: _recording_os_client()
        svc = OpenSearchService(os_config)
        a, b = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            a.run_until_complete(svc.connect())
            client_a = a.run_until_complete(svc._ensure_client())
            client_b = b.run_until_complete(svc._ensure_client())

            assert client_b is not client_a
            # Alternating loops no longer swap one slot: each keeps its client.
            assert a.run_until_complete(svc._ensure_client()) is client_a
            assert b.run_until_complete(svc._ensure_client()) is client_b
            client_a.info.assert_awaited_once()
            client_b.info.assert_awaited_once()
            assert (client_a.closed_on, client_b.closed_on) == (None, None)
        finally:
            a.close()
            b.close()

    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    def test_disconnect_closes_each_client_on_its_owning_loop(self, mock_client_cls, os_config) -> None:
        mock_client_cls.side_effect = lambda **_: _recording_os_client()
        svc = OpenSearchService(os_config)
        owner = asyncio.new_event_loop()
        thread = threading.Thread(target=owner.run_forever, daemon=True)
        thread.start()
        here = asyncio.new_event_loop()
        try:
            here.run_until_complete(svc.connect())
            remote = asyncio.run_coroutine_threadsafe(svc._ensure_client(), owner).result(timeout=5)
            mine = here.run_until_complete(svc._ensure_client())

            here.run_until_complete(svc.disconnect())

            assert (remote.closed_on, mine.closed_on) == (owner, here)
            assert len(svc._clients) == 0
        finally:
            owner.call_soon_threadsafe(owner.stop)
            thread.join(timeout=5)
            owner.close()
            here.close()


# ---------------------------------------------------------------------------
# Service metadata
# ---------------------------------------------------------------------------


class TestServiceMetadata:
    def test_get_service_name(self, service):
        assert service.get_service_name() == "opensearch"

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

        connected_service.client.indices.create.assert_awaited_once()
        call_kwargs = connected_service.client.indices.create.call_args[1]
        assert call_kwargs["index"] == "records"
        body = call_kwargs["body"]
        assert body["settings"]["index.knn"] is True
        assert body["mappings"]["properties"]["dense_embedding"]["dimension"] == 1024
        assert body["mappings"]["properties"]["dense_embedding"]["method"]["space_type"] == "cosinesimil"
        assert body["mappings"]["properties"]["connectorIds"] == {"type": "keyword"}
        assert body["mappings"]["properties"]["recordGroupIds"] == {"type": "keyword"}

    @pytest.mark.asyncio
    async def test_create_collection_custom_name(self, connected_service):
        config = CollectionConfig(embedding_size=768)
        await connected_service.create_collection(
            collection_name="custom_col", config=config
        )
        call_kwargs = connected_service.client.indices.create.call_args[1]
        assert call_kwargs["index"] == "custom_col"

    @pytest.mark.asyncio
    async def test_create_collection_with_config(self, connected_service):
        config = CollectionConfig(
            embedding_size=384,
            sparse_idf=True,
            distance_metric=DistanceMetric.L2,
        )
        await connected_service.create_collection(config=config)

        call_kwargs = connected_service.client.indices.create.call_args[1]
        body = call_kwargs["body"]
        assert body["mappings"]["properties"]["dense_embedding"]["dimension"] == 384
        assert body["mappings"]["properties"]["dense_embedding"]["method"]["space_type"] == "l2"

    @pytest.mark.asyncio
    async def test_create_collection_dot_product(self, connected_service):
        config = CollectionConfig(distance_metric=DistanceMetric.DOT_PRODUCT)
        await connected_service.create_collection(config=config)

        body = connected_service.client.indices.create.call_args[1]["body"]
        assert body["mappings"]["properties"]["dense_embedding"]["method"]["space_type"] == "innerproduct"

    @pytest.mark.asyncio
    async def test_create_collection_creates_pipeline(self, connected_service):
        # Idempotent: GET checks existence; PUT only when absent.
        connected_service.client.transport.perform_request = AsyncMock(
            side_effect=[
                Exception("not found"),
                {"acknowledged": True},
            ]
        )
        await connected_service.create_collection(collection_name="my-idx")

        calls = connected_service.client.transport.perform_request.call_args_list
        assert calls[0][0][0] == "GET"
        assert calls[1][0][0] == "PUT"

    @pytest.mark.asyncio
    async def test_create_collection_pipeline_failure_raises(self, connected_service):
        """_ensure_rrf_pipeline now fails fast so misconfigured clusters are caught early."""
        connected_service.client.transport.perform_request = AsyncMock(
            side_effect=Exception("pipeline creation failed")
        )

        with pytest.raises(Exception, match="pipeline creation failed"):
            await connected_service.create_collection()

    @pytest.mark.asyncio
    async def test_create_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.create_collection()


# ---------------------------------------------------------------------------
# get_collection / get_collections / delete_collection
# ---------------------------------------------------------------------------


class TestCollectionOperations:
    @pytest.mark.asyncio
    async def test_get_collections(self, connected_service):
        connected_service.client.indices.get_alias.return_value = {"idx1": {}, "idx2": {}}
        result = await connected_service.get_collections()
        assert result == {"idx1": {}, "idx2": {}}

    @pytest.mark.asyncio
    async def test_get_collections_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.get_collections()

    @pytest.mark.asyncio
    async def test_get_collection(self, connected_service):
        connected_service.client.indices.get.return_value = {"my-idx": {"mappings": {}}}
        result = await connected_service.get_collection("my-idx")
        assert result == {"my-idx": {"mappings": {}}}
        connected_service.client.indices.get.assert_called_once_with(index="my-idx")

    @pytest.mark.asyncio
    async def test_get_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.get_collection("my-idx")

    @pytest.mark.asyncio
    async def test_delete_collection(self, connected_service):
        connected_service.client.indices.exists = AsyncMock(return_value=True)
        connected_service.client.indices.delete = AsyncMock(return_value={"acknowledged": True})
        connected_service.client.transport.perform_request = AsyncMock(return_value={})

        await connected_service.delete_collection("my-idx")

        connected_service.client.indices.delete.assert_awaited_once_with(index="my-idx")

    @pytest.mark.asyncio
    async def test_delete_collection_index_does_not_exist(self, connected_service):
        connected_service.client.indices.exists = AsyncMock(return_value=False)
        connected_service.client.indices.delete = AsyncMock()
        connected_service.client.transport.perform_request = AsyncMock()

        await connected_service.delete_collection("nonexistent")

        connected_service.client.indices.delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_collection_pipeline_cleanup_error_ignored(self, connected_service):
        connected_service.client.indices.exists = AsyncMock(return_value=True)
        connected_service.client.indices.delete = AsyncMock(return_value={"acknowledged": True})
        connected_service.client.transport.perform_request = AsyncMock(
            side_effect=Exception("pipeline not found")
        )

        # Should not raise even if pipeline deletion fails
        await connected_service.delete_collection("my-idx")
        connected_service.client.indices.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_collection_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.delete_collection("my-idx")


# ---------------------------------------------------------------------------
# create_index
# ---------------------------------------------------------------------------


class TestCreateIndex:
    @pytest.mark.asyncio
    async def test_create_keyword_index(self, connected_service):
        connected_service.client.indices.put_mapping = AsyncMock(return_value={"acknowledged": True})
        await connected_service.create_index("my-idx", "field1", {"type": "keyword"})
        call_kwargs = connected_service.client.indices.put_mapping.call_args[1]
        assert call_kwargs["index"] == "my-idx"
        assert call_kwargs["body"]["properties"]["field1"]["type"] == "keyword"

    @pytest.mark.asyncio
    async def test_create_text_index(self, connected_service):
        connected_service.client.indices.put_mapping = AsyncMock(return_value={"acknowledged": True})
        await connected_service.create_index("my-idx", "field1", {"type": "text"})
        call_kwargs = connected_service.client.indices.put_mapping.call_args[1]
        assert call_kwargs["body"]["properties"]["field1"]["type"] == "text"

    @pytest.mark.asyncio
    async def test_create_non_keyword_index_defaults_to_text(self, connected_service):
        connected_service.client.indices.put_mapping = AsyncMock(return_value={"acknowledged": True})
        await connected_service.create_index("my-idx", "field1", {"type": "float"})
        call_kwargs = connected_service.client.indices.put_mapping.call_args[1]
        assert call_kwargs["body"]["properties"]["field1"]["type"] == "text"

    @pytest.mark.asyncio
    async def test_create_integer_index_maps_long(self, connected_service) -> None:
        connected_service.client.indices.put_mapping = AsyncMock(return_value={"acknowledged": True})
        await connected_service.create_index("my-idx", "field1", {"type": "integer"})
        assert connected_service.client.indices.put_mapping.call_args[1]["body"]["properties"]["field1"]["type"] == "long"

    @pytest.mark.asyncio
    async def test_create_index_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.create_index("my-idx", "field1", {"type": "keyword"})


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
    async def test_min_should_match(self, connected_service):
        result = await connected_service.filter_collection(
            should={"department": "IT", "role": "admin"},
            min_should_match=1,
        )
        assert result.min_should_match == 1
        assert len(result.should) == 2

    @pytest.mark.asyncio
    async def test_min_should_match_not_set_without_should(self, connected_service):
        result = await connected_service.filter_collection(
            must={"orgId": "123"},
            min_should_match=1,
        )
        assert result.min_should_match is None

    @pytest.mark.asyncio
    async def test_not_connected(self, service):
        # filter_collection constructs a FilterExpression and does not require client
        result = await service.filter_collection(orgId="123")
        from app.services.vector_db.models import FilterExpression
        assert isinstance(result, FilterExpression)


# ---------------------------------------------------------------------------
# upsert_points
# ---------------------------------------------------------------------------


class TestUpsertPoints:
    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_upsert_points(self, mock_helpers, connected_service):
        mock_helpers.async_bulk = AsyncMock(return_value=(2, []))
        points = [
            VectorPoint(
                id="p1",
                dense_vector=[0.1, 0.2],
                payload={"metadata": {"orgId": "org1"}, "page_content": "hello"},
            ),
            VectorPoint(
                id="p2",
                dense_vector=[0.3, 0.4],
                payload={"metadata": {}, "page_content": "world"},
            ),
        ]
        await connected_service.upsert_points("my-idx", points)
        mock_helpers.async_bulk.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_upsert_empty_list(self, mock_helpers, connected_service):
        mock_helpers.async_bulk = AsyncMock(return_value=(0, []))
        await connected_service.upsert_points("my-idx", [])
        # Empty list still calls async_bulk with no actions
        mock_helpers.async_bulk.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upsert_not_connected(self, service):
        points = [VectorPoint(id="1", dense_vector=[0.1], payload={})]
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.upsert_points("my-idx", points)


# ---------------------------------------------------------------------------
# delete_points (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestDeletePoints:
    @pytest.mark.asyncio
    async def test_delete_points_success(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        await connected_service.delete_points("my-idx", filter_expr)

        connected_service.client.delete_by_query.assert_awaited_once()
        call_kwargs = connected_service.client.delete_by_query.call_args[1]
        assert call_kwargs["index"] == "my-idx"

    @pytest.mark.asyncio
    async def test_a_version_conflict_is_refreshed_and_retried(self, connected_service) -> None:
        """A document rewritten since the last refresh is skipped by conflicts=proceed; its points would
        stay searchable after the delete."""
        client = connected_service.client
        client.delete_by_query = AsyncMock(side_effect=[{"version_conflicts": 2}, {"version_conflicts": 0}])
        client.indices.refresh = AsyncMock()
        filter_expr = FilterExpression(must=[GenericFieldCondition(key="metadata.orgId", value="org1")])

        await connected_service.delete_points("my-idx", filter_expr)

        assert client.delete_by_query.await_count == 2
        client.indices.refresh.assert_awaited_once_with(index="my-idx")  # after the conflict

    @pytest.mark.asyncio
    async def test_a_conflict_that_does_not_clear_raises(self, connected_service) -> None:
        client = connected_service.client
        client.delete_by_query = AsyncMock(return_value={"version_conflicts": 1})
        client.indices.refresh = AsyncMock()
        filter_expr = FilterExpression(must=[GenericFieldCondition(key="metadata.orgId", value="org1")])

        with pytest.raises(RuntimeError, match="left 1 document"):
            await connected_service.delete_points("my-idx", filter_expr)

        assert client.delete_by_query.await_count == 6

    @staticmethod
    def _vr_filter(vrid: str | None) -> FilterExpression:
        conds = [GenericFieldCondition(key="metadata.orgId", value="org1")]
        if vrid:
            conds.append(GenericFieldCondition(key="metadata.virtualRecordId", value=vrid))
        return FilterExpression(must=conds)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pending", "delete_vrid", "refreshes"),
        [
            ({}, "vr-1", False),                  # nothing written since the last refresh
            ({"vr-2": 0.0}, "vr-1", False),       # another record's points: the delete cannot miss them
            ({"vr-1": 0.0}, "vr-1", True),        # the same record, just written
            ({"vr-2": 0.0}, None, True),          # names no record: any pending point could match
            ({"*": 0.0}, "vr-1", True),           # a pending point that names no record
        ],
    )
    async def test_the_index_is_refreshed_only_when_a_pending_write_could_match(
        self, connected_service, pending, delete_vrid, refreshes,
    ) -> None:
        """A document indexed since the last refresh is invisible to delete_by_query; a refresh per delete
        would cost a segment per record during a re-index."""
        import time

        client = connected_service.client
        client.indices.refresh = AsyncMock()
        now = time.monotonic()
        connected_service._unrefreshed = {"my-idx": dict.fromkeys(pending, now)} if pending else {}

        await connected_service.delete_points("my-idx", self._vr_filter(delete_vrid))

        assert (client.indices.refresh.await_count == 1) is refreshes
        if refreshes:
            assert "my-idx" not in connected_service._unrefreshed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("setting", "age", "refreshes"),
        [
            (_settings("30s"), 60, False),                      # the default the provider creates: visible
            (_settings("5m"), 60, True),                        # a longer interval: 60 s is not enough
            (_settings("5m"), 400, False),                      # ...but 400 s is
            (_settings("500ms"), 10, False),
            (_settings(None, default="1s"), 10, False),         # unset on the index: the cluster default
            (_settings("-1"), 10_000, True),                    # never refreshes by itself (bulk load, restore)
            (_settings("garbage"), 10_000, True),               # unreadable: do not assume
        ],
    )
    async def test_the_visibility_window_follows_the_indexs_refresh_interval(
        self, connected_service, setting, age, refreshes,
    ) -> None:
        import time

        client = connected_service.client
        client.indices.refresh = AsyncMock()
        client.indices.get_settings = AsyncMock(return_value=setting)
        connected_service._unrefreshed = {"my-idx": {"vr-1": time.monotonic() - age}}

        await connected_service.delete_points("my-idx", self._vr_filter("vr-1"))

        assert (client.indices.refresh.await_count == 1) is refreshes

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setting", [_settings("-1"), "error"])
    async def test_an_index_that_does_not_refresh_by_itself_refreshes_every_delete(self, connected_service, setting) -> None:
        """Even with nothing pending from this process: another process's writes would never become visible."""
        client = connected_service.client
        client.indices.refresh = AsyncMock()
        client.indices.get_settings = (
            AsyncMock(side_effect=RuntimeError("no settings")) if setting == "error" else AsyncMock(return_value=setting)
        )

        await connected_service.delete_points("my-idx", self._vr_filter("vr-1"))

        client.indices.refresh.assert_awaited_once_with(index="my-idx")

    @pytest.mark.asyncio
    async def test_the_interval_is_read_once_and_read_again_later(self, connected_service) -> None:
        client = connected_service.client
        client.indices.refresh = AsyncMock()

        def interval_reads() -> int:
            return sum(c.kwargs.get("name") == "index.refresh_interval" for c in client.indices.get_settings.await_args_list)

        await connected_service.delete_points("my-idx", self._vr_filter("vr-1"))
        await connected_service.delete_points("my-idx", self._vr_filter("vr-2"))
        assert interval_reads() == 1  # cached

        window, read_at = connected_service._visible_after["my-idx"]
        connected_service._visible_after["my-idx"] = (window, read_at - 3600)
        client.indices.get_settings = AsyncMock(return_value=_settings("-1"))  # an operator changed it
        await connected_service.delete_points("my-idx", self._vr_filter("vr-3"))

        assert interval_reads() == 1
        client.indices.refresh.assert_awaited_once()  # now every delete refreshes

    @pytest.mark.asyncio
    async def test_a_length_bound_on_virtual_records_does_not_pin_anything(self, connected_service) -> None:
        """A count-only condition carries no id; treating it as one skipped the refresh for a pending point."""
        import time

        client = connected_service.client
        client.indices.refresh = AsyncMock()
        connected_service._unrefreshed = {"my-idx": {"vr-9": time.monotonic()}}
        flt = FilterExpression(must=[
            GenericFieldCondition(key="metadata.orgId", value="org1"),
            GenericFieldCondition(key="metadata.connectorIds", value="c1"),
            GenericFieldCondition(key="metadata.virtualRecordId", values_count_lte=1),
        ])

        await connected_service.delete_points("my-idx", flt)

        client.indices.refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_write_noted_while_the_refresh_ran_stays_pending(self, connected_service) -> None:
        """The refresh covers what was noted before it began; a concurrent upsert noted during it may not be
        in it, and a later delete must still refresh for it."""
        import asyncio
        import time

        from app.services.vector_db.models import VectorPoint

        client = connected_service.client
        connected_service._unrefreshed = {"my-idx": {"vr-1": time.monotonic()}}

        async def refresh_while_another_upsert_lands(**_kw: object) -> None:
            await asyncio.sleep(0.01)
            connected_service._note_unrefreshed(
                "my-idx", [VectorPoint(id="n", dense_vector=[0.1], payload={"metadata": {"virtualRecordId": "vr-new"}})],
            )

        client.indices.refresh = AsyncMock(side_effect=refresh_while_another_upsert_lands)

        await connected_service.delete_points("my-idx", self._vr_filter("vr-1"))

        assert set(connected_service._unrefreshed["my-idx"]) == {"vr-new"}

    @pytest.mark.asyncio
    async def test_an_upsert_with_refresh_clears_only_what_it_covered(self, connected_service) -> None:
        import time

        from app.services.vector_db.models import VectorPoint

        before = time.monotonic() - 1
        connected_service._unrefreshed = {"my-idx": {"old": before}}

        async def bulk_while_another_upsert_lands(*_a: object, **_kw: object) -> tuple:
            connected_service._note_unrefreshed(
                "my-idx", [VectorPoint(id="n", dense_vector=[0.1], payload={"metadata": {"virtualRecordId": "vr-new"}})],
            )
            return (1, [])

        pts = [VectorPoint(id="a", dense_vector=[0.1], payload={"metadata": {"virtualRecordId": "vr-1"}})]
        with patch(
            "app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk",
            new=AsyncMock(side_effect=bulk_while_another_upsert_lands),
        ):
            await connected_service.upsert_points("my-idx", pts, refresh=True)

        assert set(connected_service._unrefreshed["my-idx"]) == {"vr-new"}

    @pytest.mark.asyncio
    async def test_an_empty_upsert_with_refresh_clears_nothing(self, connected_service) -> None:
        """No bulk request is sent for no points, so no refresh happens and the pending writes are still pending."""
        import time

        connected_service._unrefreshed = {"my-idx": {"vr-1": time.monotonic() - 1}}
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=AsyncMock(return_value=(0, []))):
            await connected_service.upsert_points("my-idx", [], refresh=True)

        assert set(connected_service._unrefreshed["my-idx"]) == {"vr-1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refresh", [False, True])
    async def test_points_of_a_bulk_that_fails_part_way_are_still_noted(self, connected_service, refresh) -> None:
        from app.services.vector_db.models import VectorPoint

        pts = [VectorPoint(id="a", dense_vector=[0.1], payload={"metadata": {"virtualRecordId": "vr-1"}})]
        with patch(
            "app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk",
            new=AsyncMock(side_effect=RuntimeError("chunk 2 failed")),
        ), pytest.raises(RuntimeError, match="chunk 2"):
            await connected_service.upsert_points("my-idx", pts, refresh=refresh)

        assert set(connected_service._unrefreshed["my-idx"]) == {"vr-1"}

    @pytest.mark.asyncio
    async def test_upserts_are_noted_as_unrefreshed(self, connected_service) -> None:
        from app.services.vector_db.models import VectorPoint

        pts = [
            VectorPoint(id="a", dense_vector=[0.1], payload={"metadata": {"virtualRecordId": "vr-1"}}),
            VectorPoint(id="b", dense_vector=[0.1], payload={"metadata": {"entityId": "e"}}),
        ]
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=AsyncMock(return_value=(2, []))):
            await connected_service.upsert_points("my-idx", pts)

        assert set(connected_service._unrefreshed["my-idx"]) == {"vr-1", "*"}

    @pytest.mark.asyncio
    async def test_delete_points_empty_filter(self, connected_service):
        filter_expr = FilterExpression()
        with pytest.raises(ValueError, match="empty filter"):
            await connected_service.delete_points("my-idx", filter_expr)

    @pytest.mark.asyncio
    async def test_delete_points_not_connected(self, service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.delete_points("my-idx", filter_expr)


# ---------------------------------------------------------------------------
# query_nearest_points (accepts HybridSearchRequest)
# ---------------------------------------------------------------------------


class TestQueryNearestPoints:
    @pytest.mark.asyncio
    async def test_hybrid_query(self, connected_service):
        connected_service.client.search = AsyncMock(return_value={
            "hits": {
                "hits": [
                    {
                        "_id": "doc-1",
                        "_score": 0.95,
                        "_source": {
                            "metadata": {"orgId": "org1"},
                            "page_content": "hello",
                        },
                    }
                ]
            }
        })

        req = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            text_query="hello",
            limit=10,
            fusion_method=FusionMethod.RRF,
        )
        results = await connected_service.query_nearest_points("my-idx", [req])

        assert len(results) == 1
        assert len(results[0]) == 1
        assert results[0][0].id == "doc-1"
        assert results[0][0].score == pytest.approx(2 / 61)    # first on both legs: RRF with the constant 60
        assert results[0][0].payload["page_content"] == "hello"

    @pytest.mark.asyncio
    async def test_query_multiple_requests(self, connected_service):
        connected_service.client.search = AsyncMock(return_value={
            "hits": {"hits": [
                {"_id": "d1", "_score": 0.9, "_source": {"metadata": {}, "page_content": "a"}},
            ]}
        })

        req1 = HybridSearchRequest(dense_query=[0.1], limit=5)
        req2 = HybridSearchRequest(text_query="test", limit=5)
        results = await connected_service.query_nearest_points("my-idx", [req1, req2])

        assert len(results) == 2
        assert connected_service.client.search.await_count == 2

    @pytest.mark.asyncio
    async def test_query_with_filter(self, connected_service):
        connected_service.client.search = AsyncMock(return_value={"hits": {"hits": []}})

        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        req = HybridSearchRequest(
            dense_query=[0.1, 0.2],
            filter=filter_expr,
            limit=10,
        )
        results = await connected_service.query_nearest_points("my-idx", [req])
        assert len(results) == 1
        assert results[0] == []

    @pytest.mark.asyncio
    async def test_query_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.query_nearest_points("my-idx", [])


# ---------------------------------------------------------------------------
# scroll (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestScroll:
    @pytest.mark.asyncio
    async def test_scroll_success(self, connected_service):
        call_count = 0

        async def search_side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return {
                    "hits": {
                        "hits": [
                            {
                                "_id": "doc-1",
                                "sort": ["doc-1"],
                                "_source": {
                                    "metadata": {"orgId": "org1"},
                                    "page_content": "hello",
                                },
                            }
                        ]
                    }
                }
            return {"hits": {"hits": []}}

        connected_service.client.search = search_side_effect

        filter_expr = FilterExpression()
        result = await connected_service.scroll("my-idx", filter_expr, 100)

        from app.services.vector_db.models import ScrollResult
        assert isinstance(result, ScrollResult)
        assert len(result.points) == 1
        assert result.points[0].id == "doc-1"
        assert result.points[0].payload["page_content"] == "hello"
        assert result.next_offset is None

    @pytest.mark.asyncio
    async def test_scroll_pagination(self, connected_service):
        call_count = 0

        async def search_side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return {
                    "hits": {
                        "hits": [
                            {"_id": f"doc-{i}", "sort": [f"doc-{i}"], "_source": {"metadata": {}, "page_content": f"p{i}"}}
                            for i in range(3)
                        ]
                    }
                }
            return {"hits": {"hits": []}}

        connected_service.client.search = search_side_effect

        filter_expr = FilterExpression()
        result = await connected_service.scroll("my-idx", filter_expr, 100)

        from app.services.vector_db.models import ScrollResult
        assert isinstance(result, ScrollResult)
        assert len(result.points) == 3

    @pytest.mark.asyncio
    async def test_scroll_respects_limit(self, connected_service):
        connected_service.client.search = AsyncMock(return_value={
            "hits": {
                "hits": [
                    {"_id": f"doc-{i}", "sort": [f"doc-{i}"], "_source": {"metadata": {}, "page_content": f"p{i}"}}
                    for i in range(10)
                ]
            }
        })

        filter_expr = FilterExpression()
        result = await connected_service.scroll("my-idx", filter_expr, 5)

        from app.services.vector_db.models import ScrollResult
        assert isinstance(result, ScrollResult)
        assert len(result.points) == 5

    @pytest.mark.asyncio
    async def test_scroll_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.scroll("my-idx", FilterExpression(), 100)


# ---------------------------------------------------------------------------
# overwrite_payload (accepts FilterExpression)
# ---------------------------------------------------------------------------


class TestOverwritePayload:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pending", "write_vrid", "refreshes"),
        [
            ({}, "vr-1", False),             # nothing written since the last refresh
            ({"vr-2": 0.0}, "vr-1", False),  # another record's points: the update cannot miss them
            ({"vr-1": 0.0}, "vr-1", True),   # the same record, just written
            ({"*": 0.0}, "vr-1", True),      # a pending point that names no record
        ],
    )
    async def test_the_index_is_refreshed_before_an_update_only_when_a_pending_write_could_match(
        self, connected_service, pending, write_vrid, refreshes,
    ) -> None:
        """update_by_query runs on the last refreshed view: a point written since then keeps the payload it was written with unless the
        index is refreshed first (the membership resync after a write)."""
        import time

        client = connected_service.client
        order: list[str] = []
        client.indices.refresh = AsyncMock(side_effect=lambda **k: order.append("refresh"))
        client.update_by_query = AsyncMock(side_effect=lambda **k: order.append("update"))
        connected_service._unrefreshed = {"my-idx": dict.fromkeys(pending, time.monotonic())} if pending else {}
        flt = TestDeletePoints._vr_filter(write_vrid)

        await connected_service.overwrite_payload("my-idx", {"connectorIds": ["c2"]}, flt)

        assert order == (["refresh", "update"] if refreshes else ["update"])
        if refreshes:
            # what was pending is gone; the update's own write is the only one left
            assert set(connected_service._unrefreshed.get("my-idx", {})) <= {write_vrid}

    @pytest.mark.asyncio
    async def test_a_second_update_of_the_same_record_refreshes_first_because_the_first_left_a_pending_write(self, connected_service) -> None:
        """The scope write and then the membership write of one resync: the first update is a new version the index has not refreshed,
        so the second would search the old version, hit a version conflict that conflicts=proceed skips, and change nothing."""
        client = connected_service.client
        order: list[str] = []
        client.indices.refresh = AsyncMock(side_effect=lambda **k: order.append("refresh"))
        client.update_by_query = AsyncMock(side_effect=lambda **k: order.append("update"))
        connected_service._unrefreshed = {}
        flt = TestDeletePoints._vr_filter("vr-1")

        await connected_service.overwrite_payload("my-idx", {"stamp": "s1"}, flt)
        await connected_service.overwrite_payload("my-idx", {"connectorIds": ["c2"]}, flt)

        assert order == ["update", "refresh", "update"]

    @pytest.mark.asyncio
    async def test_an_update_of_another_record_does_not_make_the_next_one_refresh(self, connected_service) -> None:
        client = connected_service.client
        client.indices.refresh = AsyncMock()
        client.update_by_query = AsyncMock()
        connected_service._unrefreshed = {}

        await connected_service.overwrite_payload("my-idx", {"a": 1}, TestDeletePoints._vr_filter("vr-1"))
        await connected_service.overwrite_payload("my-idx", {"a": 1}, TestDeletePoints._vr_filter("vr-2"))

        client.indices.refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_update_that_refreshes_does_not_clear_another_records_pending_write(self, connected_service) -> None:
        """refresh=True refreshes the shards the update changed (none when it changed nothing): another record's pending marker stays, so a
        later update or delete of that record still refreshes first."""
        import time

        client = connected_service.client
        client.indices.refresh = AsyncMock()
        client.update_by_query = AsyncMock()
        connected_service._unrefreshed = {"my-idx": {"vr-b": time.monotonic()}}

        await connected_service.overwrite_payload("my-idx", {"a": 1}, TestDeletePoints._vr_filter("vr-1"), refresh=True)

        assert "vr-b" in connected_service._unrefreshed["my-idx"], "the update's refresh cleared a marker it did not cover"
        client.indices.refresh.assert_not_awaited()  # nothing of vr-1 was pending, so no pre-refresh either

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [RuntimeError("batch 3 failed"), asyncio.CancelledError()])
    @pytest.mark.parametrize("refresh", [False, True])
    async def test_an_update_that_fails_part_way_leaves_its_points_pending(self, connected_service, failure, refresh) -> None:
        """Earlier batches may have been applied (and a failed request refreshes nothing): the next update of the same points must refresh first."""
        client = connected_service.client
        order: list[str] = []
        client.indices.refresh = AsyncMock(side_effect=lambda **k: order.append("refresh"))
        client.update_by_query = AsyncMock(side_effect=[failure, None])
        connected_service._unrefreshed = {}
        flt = TestDeletePoints._vr_filter("vr-1")

        with pytest.raises(type(failure)):
            await connected_service.overwrite_payload("my-idx", {"a": 1}, flt, refresh=refresh)
        await connected_service.overwrite_payload("my-idx", {"b": 1}, flt)

        assert order == ["refresh"]

    @pytest.mark.asyncio
    async def test_overwrite_payload_success(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        await connected_service.overwrite_payload("my-idx", {"status": "active"}, filter_expr)

        connected_service.client.update_by_query.assert_awaited_once()
        call_kwargs = connected_service.client.update_by_query.call_args[1]
        assert call_kwargs["index"] == "my-idx"
        assert "script" in call_kwargs["body"]
        assert "query" in call_kwargs["body"]

    @pytest.mark.asyncio
    async def test_overwrite_payload_multiple_fields(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
        )
        await connected_service.overwrite_payload(
            "my-idx",
            {"status": "active", "version": 2},
            filter_expr,
        )

        call_kwargs = connected_service.client.update_by_query.call_args[1]
        script = call_kwargs["body"]["script"]
        assert script["params"]["p_status"] == "active"
        assert script["params"]["p_version"] == 2

    @pytest.mark.asyncio
    async def test_overwrite_payload_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.overwrite_payload(
                "my-idx",
                {},
                FilterExpression(
                    must=[GenericFieldCondition(key="metadata.orgId", value="org1")]
                ),
            )

    @pytest.mark.asyncio
    async def test_overwrite_payload_empty_filter_raises(self, connected_service):
        with pytest.raises(ValueError, match="empty filter"):
            await connected_service.overwrite_payload("my-idx", {"k": "v"}, FilterExpression())


class TestSetPayload:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self, connected_service):
        with pytest.raises(ValueError, match="empty"):
            await connected_service.set_payload(
                "my-idx", {"connectorIds": ["c1"]}, FilterExpression()
            )
        connected_service.client.update_by_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_merges_top_level_membership_fields(self, connected_service):
        filter_expr = FilterExpression(
            must=[GenericFieldCondition(key="metadata.orgId", value="o1"), GenericFieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await connected_service.set_payload(
            "my-idx",
            {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]},
            filter_expr,
        )

        connected_service.client.update_by_query.assert_awaited_once()
        body = connected_service.client.update_by_query.call_args.kwargs["body"]
        script = body["script"]["source"]
        assert "ctx._source['connectorIds']" in script
        assert "ctx._source['recordGroupIds']" in script
        assert script.count("ctx._source.metadata") == 0
        assert body["script"]["params"]["p_connectorIds"] == ["c1", "c2"]
        assert body["script"]["params"]["p_recordGroupIds"] == ["g1"]


# ---------------------------------------------------------------------------
# Hybrid query builder (OpenSearchUtils) — merged from test_opensearch_provider
# ---------------------------------------------------------------------------


class TestOpenSearchHybridQueryBuilder:
    def test_both_legs_when_text_and_dense(self):
        req = HybridSearchRequest(
            dense_query=[0.1, 0.2],
            text_query="hello",
            limit=10,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        assert "query" in body
        query = body["query"]
        assert "hybrid" in query
        assert len(query["hybrid"]["queries"]) == 2

    def test_dense_only_when_no_text(self):
        req = HybridSearchRequest(dense_query=[0.1, 0.2], limit=5)
        body = OpenSearchUtils.build_hybrid_query(req)
        assert "query" in body
        query = body["query"]
        assert "knn" in str(query)

    def test_filter_inside_knn_clause(self):
        """Filter must be placed INSIDE the knn clause for pre-filtering (critical for recall)."""
        req = HybridSearchRequest(
            dense_query=[0.1],
            text_query="test",
            filter=FilterExpression(
                must=[FieldCondition(key="metadata.orgId", value="org1")]
            ),
            limit=5,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        query_str = str(body["query"])
        # Filter must NOT be a top-level post_filter
        assert "post_filter" not in str(body)
        # Filter value must appear somewhere (inside knn or bool leg)
        assert "org1" in query_str
        # Verify filter is inside the knn subquery
        hybrid_queries = body["query"]["hybrid"]["queries"]
        knn_queries = [q for q in hybrid_queries if "knn" in q]
        assert len(knn_queries) == 1
        knn_params = knn_queries[0]["knn"]["dense_embedding"]
        assert "filter" in knn_params, (
            "Filter must be embedded inside knn.dense_embedding for pre-filtering"
        )

    def test_match_all_when_no_legs(self):
        req = HybridSearchRequest(limit=5)
        body = OpenSearchUtils.build_hybrid_query(req)
        assert body["query"] == {"match_all": {}}


# ---------------------------------------------------------------------------
# OpenSearch filter expression builder — merged from test_opensearch_provider
# ---------------------------------------------------------------------------


class TestOpenSearchFilterBuilder:
    def test_must_filter(self):
        expr = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1")])
        q = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert "bool" in q
        assert "must" in q["bool"]
        assert q["bool"]["must"][0]["term"]["metadata.orgId"] == "o1"

    def test_should_with_terms(self):
        expr = FilterExpression(
            should=[FieldCondition(key="metadata.virtualRecordId", values=["a", "b"])]
        )
        q = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert "should" in q["bool"]

    def test_empty_returns_match_all(self):
        q = OpenSearchUtils.filter_expression_to_bool_query(FilterExpression())
        assert q == {"match_all": {}}


# ===========================================================================
# Phase 3 regression: OpenSearch correctness + auth seam
# ===========================================================================

from unittest.mock import patch


def _make_os_service():
    """Create an OpenSearchService with a mocked async client."""
    from app.services.vector_db.opensearch.opensearch import OpenSearchService
    from app.services.vector_db.models import FilterExpression, VectorDBCapabilities

    svc = OpenSearchService.__new__(OpenSearchService)
    svc.config_service = MagicMock()
    svc._cfg = None
    svc._unrefreshed = {}
    svc._visible_after = {}
    client = MagicMock()
    # Make transport.perform_request awaitable for pipeline tests
    client.transport = MagicMock()
    client.transport.perform_request = AsyncMock()
    client.indices = MagicMock()
    client.indices.exists = AsyncMock(return_value=False)
    client.indices.create = AsyncMock()
    client.indices.refresh = AsyncMock()
    client.search = AsyncMock(return_value={"hits": {"hits": []}})
    client.indices.get_mapping = AsyncMock(return_value={})
    client.delete_by_query = AsyncMock()
    client.update_by_query = AsyncMock()
    svc.client = client
    return svc


class TestOpenSearchPipelineGating:
    @pytest.mark.asyncio
    async def test_single_leg_query_omits_search_pipeline(self):
        """Dense-only request must not pass search_pipeline kwarg to client.search."""
        from app.services.vector_db.models import HybridSearchRequest, FilterExpression
        svc = _make_os_service()

        req = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            text_query=None,  # single-leg (dense only)
            filter=FilterExpression(),
            limit=5,
        )
        await svc.query_nearest_points("records", [req])

        call_kwargs = svc.client.search.call_args.kwargs
        assert "params" not in call_kwargs or "search_pipeline" not in call_kwargs.get("params", {}), (
            "Single-leg query must NOT use search_pipeline"
        )

    @pytest.mark.asyncio
    async def test_hybrid_query_searches_each_leg_and_fuses_them_here(self) -> None:
        """Dense + text_query: one search per leg, none through the RRF pipeline (it ranks a tie inside a leg by where the index holds
        the points, which moves the fused scores)."""
        from app.services.vector_db.models import HybridSearchRequest, FilterExpression
        svc = _make_os_service()

        req = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            text_query="machine learning",  # hybrid
            filter=FilterExpression(),
            limit=5,
        )
        await svc.query_nearest_points("records", [req])

        calls = svc.client.search.call_args_list
        assert len(calls) == 2
        assert all("search_pipeline" not in (c.kwargs.get("params") or {}) for c in calls)
        assert sorted("knn" in c.kwargs["body"]["query"] for c in calls) == [False, True]


class TestOpenSearchAuthSeam:
    def test_build_client_basic_auth_honors_ssl_flags(self):
        """_build_client with basic auth + SSL must produce correct client kwargs."""
        from app.services.vector_db.opensearch.opensearch import OpenSearchService
        from app.services.vector_db.opensearch.config import OpenSearchConfig

        cfg = OpenSearchConfig(
            host="myhost", port=9200,
            username="admin", password="secret",
            use_ssl=True, verify_certs=True, ssl_show_warn=False,
            timeout=60, auth_type="basic"
        )
        with patch(
            "app.services.vector_db.opensearch.opensearch.AsyncOpenSearch"
        ) as mock_client_cls:
            mock_client_cls.return_value = MagicMock()
            OpenSearchService._build_client(cfg)

        call_kw = mock_client_cls.call_args.kwargs
        assert call_kw.get("use_ssl") is True
        assert call_kw.get("verify_certs") is True
        assert call_kw.get("http_auth") == ("admin", "secret")

    def test_unknown_auth_type_raises(self):
        """auth_type='aws_iam' must raise ValueError naming the unsupported type."""
        from app.services.vector_db.opensearch.opensearch import OpenSearchService
        from app.services.vector_db.opensearch.config import OpenSearchConfig

        cfg = OpenSearchConfig(auth_type="aws_iam")
        with pytest.raises(ValueError, match="aws_iam"):
            OpenSearchService._build_client(cfg)


class TestOverwritePayloadPainlessScript:
    @pytest.mark.asyncio
    async def test_overwrite_payload_painless_nested(self):
        """Dotted key 'metadata.status' must generate ctx._source.metadata.status."""
        svc = _make_os_service()
        from app.services.vector_db.models import FilterExpression, FieldCondition

        filter_expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await svc.overwrite_payload("records", {"metadata.status": "archived"}, filter_expr)

        body = svc.client.update_by_query.call_args.kwargs.get("body") or \
               svc.client.update_by_query.call_args.args[0] if svc.client.update_by_query.call_args.args else \
               svc.client.update_by_query.call_args.kwargs.get("body", {})
        script_source = body.get("script", {}).get("source", "")
        assert "ctx._source.metadata.status" in script_source, (
            f"Expected nested Painless path 'ctx._source.metadata.status' in: {script_source!r}"
        )
        assert "ctx._source['metadata.status']" not in script_source, (
            "Must not use literal top-level key with dotted name"
        )

    @pytest.mark.asyncio
    async def test_overwrite_payload_top_level_key(self):
        """A plain (non-dotted) key uses ctx._source['key'] syntax."""
        svc = _make_os_service()
        from app.services.vector_db.models import FilterExpression, FieldCondition

        filter_expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await svc.overwrite_payload("records", {"page_content": "new"}, filter_expr)

        body = svc.client.update_by_query.call_args.kwargs.get("body", {})
        script_source = body.get("script", {}).get("source", "")
        assert "ctx._source['page_content']" in script_source


class TestOpenSearchDeletePoints:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self):
        """delete_points with empty FilterExpression must raise ValueError."""
        from app.services.vector_db.models import FilterExpression
        svc = _make_os_service()
        with pytest.raises(ValueError, match="empty filter"):
            await svc.delete_points("records", FilterExpression())

    @pytest.mark.asyncio
    async def test_delete_by_query_params(self):
        """delete_by_query must be called with conflicts/slices/wait_for_completion."""
        from app.services.vector_db.models import FilterExpression, FieldCondition
        svc = _make_os_service()
        svc.client.delete_by_query = AsyncMock(return_value={"version_conflicts": 0})
        svc.client.indices.refresh = AsyncMock()

        filt = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await svc.delete_points("records", filt)

        call_kwargs = svc.client.delete_by_query.call_args.kwargs
        assert call_kwargs.get("conflicts") == "proceed"
        assert call_kwargs.get("slices") == "auto"
        assert call_kwargs.get("wait_for_completion") is True


class TestEnsureRrfPipelineIdempotent:
    @pytest.mark.asyncio
    async def test_create_collection_skips_existing_pipeline(self):
        """_ensure_rrf_pipeline must skip PUT when pipeline GET returns success."""
        svc = _make_os_service()
        svc.client.indices.exists = AsyncMock(return_value=False)
        svc.client.indices.create = AsyncMock()
        # GET pipeline returns 200 (pipeline already exists)
        svc.client.transport.perform_request = AsyncMock(return_value={})

        from app.services.vector_db.models import CollectionConfig
        await svc.create_collection("records", CollectionConfig(embedding_size=1024))

        # transport.perform_request called once (GET) — no PUT because pipeline exists
        calls = svc.client.transport.perform_request.call_args_list
        methods = [c.args[0] if c.args else c.kwargs.get("method") for c in calls]
        assert "PUT" not in methods, (
            "Pipeline PUT must be skipped when GET returns 200 (pipeline already exists)"
        )


# ===========================================================================
# New tests for performance optimisation changes
# ===========================================================================


class TestOpenSearchConfigTuningParams:
    """Verify OpenSearchConfig new tuning fields default and parse correctly."""

    def test_defaults(self):
        cfg = OpenSearchConfig()
        assert cfg.m == 16
        assert cfg.ef_construction == 128
        assert cfg.ef_search == 100
        assert cfg.quantization_bits == 7
        assert cfg.confidence_interval == 0.99
        assert cfg.rrf_rank_constant == 60

    def test_from_dict_snake_case(self):
        cfg = OpenSearchConfig.from_dict({
            "host": "myhost",
            "port": 9201,
            "m": 32,
            "ef_search": 200,
            "quantization_bits": 0,
        })
        assert cfg.m == 32
        assert cfg.ef_search == 200
        assert cfg.quantization_bits == 0

    def test_from_dict_camel_case(self):
        cfg = OpenSearchConfig.from_dict({
            "quantizationBits": 7,
            "confidenceInterval": 0.95,
            "efSearch": 128,
            "rrfRankConstant": 30,
        })
        assert cfg.quantization_bits == 7
        assert cfg.confidence_interval == 0.95
        assert cfg.ef_search == 128
        assert cfg.rrf_rank_constant == 30

    def test_quantization_disabled_when_bits_zero(self):
        """bits=0 must signal: omit encoder block from index mapping."""
        cfg = OpenSearchConfig.from_dict({"quantizationBits": 0})
        assert cfg.quantization_bits == 0

    def test_opensearch_config_property_round_trips(self):
        """opensearch_config dict must include all new fields for etcd serialisation."""
        cfg = OpenSearchConfig(m=24, ef_search=150, quantization_bits=0, rrf_rank_constant=45)
        d = cfg.opensearch_config
        assert d["m"] == 24
        assert d["efSearch"] == 150
        assert d["quantizationBits"] == 0
        assert d["rrfRankConstant"] == 45


class TestCreateCollectionOptimisations:
    """Extend TestCreateCollection with checks for the performance optimisation changes."""

    @pytest.mark.asyncio
    async def test_create_collection_uses_m16_by_default(self, connected_service):
        """m must default to 16, not 48."""
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        hnsw_params = body["mappings"]["properties"]["dense_embedding"]["method"]["parameters"]
        assert hnsw_params["m"] == 16

    @pytest.mark.asyncio
    async def test_create_collection_ef_search_in_settings(self, connected_service):
        """ef_search must appear in index settings."""
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        assert body["settings"].get("index.knn.algo_param.ef_search") == 100

    @pytest.mark.asyncio
    async def test_create_collection_has_sq_encoder(self, connected_service):
        """7-bit scalar quantization encoder must be present by default."""
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        params = body["mappings"]["properties"]["dense_embedding"]["method"]["parameters"]
        assert "encoder" in params
        assert params["encoder"]["name"] == "sq"
        assert params["encoder"]["parameters"]["bits"] == 7

    @pytest.mark.asyncio
    async def test_create_collection_quantization_disabled(self, connected_service):
        """When _cfg.quantization_bits == 0, encoder block must be omitted."""
        connected_service._cfg = OpenSearchConfig(quantization_bits=0)
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        params = body["mappings"]["properties"]["dense_embedding"]["method"]["parameters"]
        assert "encoder" not in params

    @pytest.mark.asyncio
    async def test_create_collection_custom_m_from_config(self, connected_service):
        """m from _cfg must be forwarded into the index body."""
        connected_service._cfg = OpenSearchConfig(m=32)
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        hnsw_params = body["mappings"]["properties"]["dense_embedding"]["method"]["parameters"]
        assert hnsw_params["m"] == 32

    @pytest.mark.asyncio
    async def test_create_collection_custom_ef_search_from_config(self, connected_service):
        """ef_search from _cfg must appear in index settings."""
        connected_service._cfg = OpenSearchConfig(ef_search=200)
        await connected_service.create_collection()
        body = connected_service.client.indices.create.call_args[1]["body"]
        assert body["settings"].get("index.knn.algo_param.ef_search") == 200


class TestUpsertPointsRefreshBehavior:
    """Verify upsert_points is lean: no per-call refresh_interval toggling and
    no forced refresh, since the pipeline calls it in many small concurrent
    batches where index-wide refresh management is racy and segment-proliferating.
    """

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_no_refresh_interval_toggling(self, mock_helpers, connected_service):
        """upsert_points must NOT toggle index.refresh_interval (racy under concurrency)."""
        mock_helpers.async_bulk = AsyncMock(return_value=(2, []))
        connected_service.client.indices.put_settings = AsyncMock()
        connected_service.client.indices.refresh = AsyncMock()

        points = [VectorPoint(id="p1", dense_vector=[0.1], payload={})]
        await connected_service.upsert_points("my-idx", points)

        connected_service.client.indices.put_settings.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_no_forced_refresh_by_default(self, mock_helpers, connected_service):
        """Default upsert must not force an indices.refresh (avoids per-batch segments)."""
        mock_helpers.async_bulk = AsyncMock(return_value=(2, []))
        connected_service.client.indices.refresh = AsyncMock()

        points = [VectorPoint(id="p1", dense_vector=[0.1], payload={})]
        await connected_service.upsert_points("my-idx", points)

        connected_service.client.indices.refresh.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_async_bulk_refresh_false_by_default(self, mock_helpers, connected_service):
        """async_bulk must be called with refresh=False by default."""
        mock_helpers.async_bulk = AsyncMock(return_value=(1, []))

        points = [VectorPoint(id="p1", dense_vector=[0.1], payload={})]
        await connected_service.upsert_points("my-idx", points)

        call_kwargs = mock_helpers.async_bulk.call_args[1]
        assert call_kwargs.get("refresh") is False

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.os_helpers")
    async def test_async_bulk_refresh_true_when_requested(self, mock_helpers, connected_service):
        """refresh=True must be forwarded to async_bulk for read-after-write callers."""
        mock_helpers.async_bulk = AsyncMock(return_value=(1, []))

        points = [VectorPoint(id="p1", dense_vector=[0.1], payload={})]
        await connected_service.upsert_points("my-idx", points, refresh=True)

        call_kwargs = mock_helpers.async_bulk.call_args[1]
        assert call_kwargs.get("refresh") is True


class TestForceMerge:
    """Verify force_merge delegates correctly to the forcemerge API."""

    @pytest.mark.asyncio
    async def test_force_merge_calls_forcemerge_api(self, connected_service):
        connected_service.client.indices.forcemerge = AsyncMock(return_value={})
        await connected_service.force_merge("my-idx")
        connected_service.client.indices.forcemerge.assert_awaited_once_with(
            index="my-idx",
            max_num_segments=1,
            request_timeout=600,
        )

    @pytest.mark.asyncio
    async def test_force_merge_refreshes_after_merging(self, connected_service) -> None:
        """Without the refresh, searches read the old segments for up to 30s."""
        calls = []
        connected_service.client.indices.forcemerge = AsyncMock(
            side_effect=lambda **_: calls.append("forcemerge")
        )
        connected_service.client.indices.refresh = AsyncMock(
            side_effect=lambda **_: calls.append("refresh")
        )
        await connected_service.force_merge("my-idx")
        assert calls == ["forcemerge", "refresh"]
        connected_service.client.indices.refresh.assert_awaited_once_with(index="my-idx")

    @pytest.mark.asyncio
    async def test_force_merge_custom_segments(self, connected_service):
        connected_service.client.indices.forcemerge = AsyncMock(return_value={})
        await connected_service.force_merge("my-idx", max_segments=5)
        call_kwargs = connected_service.client.indices.forcemerge.call_args[1]
        assert call_kwargs["max_num_segments"] == 5

    @pytest.mark.asyncio
    async def test_force_merge_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.force_merge("my-idx")


class TestWarmup:
    """Verify warmup delegates correctly to the k-NN warmup API."""

    @pytest.mark.asyncio
    async def test_warmup_calls_knn_warmup_api(self, connected_service):
        connected_service.client.transport.perform_request = AsyncMock(return_value={})
        await connected_service.warmup("my-idx")
        connected_service.client.transport.perform_request.assert_awaited_once_with(
            "GET", "/_plugins/_knn/warmup/my-idx"
        )

    @pytest.mark.asyncio
    async def test_warmup_not_connected(self, service):
        with pytest.raises(RuntimeError, match="config not loaded"):
            await service.warmup("my-idx")


class TestRrfPipelineConfigurable:
    """Verify the RRF pipeline body uses rank_constant from OpenSearchConfig."""

    @pytest.mark.asyncio
    async def test_rrf_pipeline_default_rank_constant(self, connected_service):
        """_ensure_rrf_pipeline must use rank_constant=60 by default."""
        connected_service.client.transport.perform_request = AsyncMock(
            side_effect=[Exception("not found"), {"acknowledged": True}]
        )
        await connected_service._ensure_rrf_pipeline("my-idx")

        put_call = connected_service.client.transport.perform_request.call_args_list[1]
        body = put_call[1]["body"]
        rrf_cfg = body["phase_results_processors"][0]["score-ranker-processor"]["combination"]
        assert rrf_cfg["technique"] == "rrf"
        assert rrf_cfg["rank_constant"] == 60

    @pytest.mark.asyncio
    async def test_rrf_pipeline_custom_rank_constant(self, connected_service):
        """When _cfg sets rrf_rank_constant, the pipeline body must reflect it."""
        connected_service._cfg = OpenSearchConfig(rrf_rank_constant=30)
        connected_service.client.transport.perform_request = AsyncMock(
            side_effect=[Exception("not found"), {"acknowledged": True}]
        )
        await connected_service._ensure_rrf_pipeline("my-idx")

        put_call = connected_service.client.transport.perform_request.call_args_list[1]
        body = put_call[1]["body"]
        rrf_cfg = body["phase_results_processors"][0]["score-ranker-processor"]["combination"]
        assert rrf_cfg["rank_constant"] == 30



class TestMergePolicy:
    """Segment count is managed by the merge policy, not periodic force-merges."""

    @pytest.mark.asyncio
    async def test_upsert_does_not_schedule_a_force_merge(self, connected_service):
        """A recurring full-index rewrite on a live index is self-perpetuating:
        one segment exceeds max_merged_segment, so TieredMergePolicy stops
        merging it and only another force-merge can reclaim its deletes."""
        assert not hasattr(connected_service, "schedule_idle_force_merge")

        with patch(
            "app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk",
            new=AsyncMock(return_value=(1, [])),
        ):
            await connected_service.upsert_points(
                "my-idx",
                [VectorPoint(id="p1", dense_vector=[0.1] * 4, payload={"metadata": {}})],
            )

        connected_service.client.indices.forcemerge.assert_not_called()

    @pytest.mark.asyncio
    async def test_index_creation_tunes_segments_per_tier(self, connected_service):
        connected_service.client.indices.exists = AsyncMock(return_value=False)
        await connected_service.create_collection("my-idx", CollectionConfig(embedding_size=4))

        body = connected_service.client.indices.create.call_args[1]["body"]
        assert body["settings"]["index.merge.policy.segments_per_tier"] == 4

    @pytest.mark.asyncio
    async def test_force_merge_remains_available_explicitly(self, connected_service):
        """Still the right tool for an index that is no longer written to."""
        await connected_service.force_merge("my-idx", max_segments=1)
        connected_service.client.indices.forcemerge.assert_awaited_once()


class TestScrollAndFanOut:
    @pytest.mark.asyncio
    async def test_scroll_sorts_on_point_id_not_underscore_id(self, connected_service):
        """Sorting on _id needs fielddata, which is disabled by default."""
        await connected_service.scroll("my-idx", FilterExpression(), limit=10)
        body = connected_service.client.search.call_args[1]["body"]
        assert body["sort"] == [{"point_id": "asc"}]

    def test_document_carries_point_id_for_sorting(self):
        doc = OpenSearchUtils.vector_point_to_document(
            VectorPoint(id="p-42", dense_vector=[0.1], payload={"metadata": {}})
        )
        assert doc["point_id"] == "p-42"

    @pytest.mark.asyncio
    async def test_query_fan_out_is_bounded(self, connected_service):
        """One request per agent source; a wide query must not open N searches."""
        import asyncio as _asyncio

        active = {"n": 0, "max": 0}

        async def _search(**kwargs):
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            await _asyncio.sleep(0.005)
            active["n"] -= 1
            return {"hits": {"hits": []}}

        connected_service.client.search = AsyncMock(side_effect=_search)
        reqs = [HybridSearchRequest(dense_query=[0.1], limit=5) for _ in range(30)]

        await connected_service.query_nearest_points("my-idx", reqs)
        assert active["max"] <= 8, f"fan-out reached {active['max']} concurrent searches"


class TestScrollMigrationGuard:
    @pytest.mark.asyncio
    async def test_full_page_without_sort_value_raises(self, connected_service):
        """Documents predating point_id have nothing to anchor search_after to;
        returning next_offset=None would look like the last page."""
        connected_service.client.search = AsyncMock(
            return_value={"hits": {"hits": [{"_id": f"p{i}", "_source": {}} for i in range(5)]}}
        )
        with pytest.raises(RuntimeError, match="point_id"):
            await connected_service.scroll("my-idx", FilterExpression(), limit=5)

    @pytest.mark.asyncio
    async def test_full_page_with_sort_value_returns_cursor(self, connected_service):
        connected_service.client.search = AsyncMock(
            return_value={
                "hits": {
                    "hits": [
                        {"_id": f"p{i}", "_source": {}, "sort": [f"p{i}"]}
                        for i in range(5)
                    ]
                }
            }
        )
        result = await connected_service.scroll("my-idx", FilterExpression(), limit=5)
        assert result.next_offset == '["p4"]'


class TestScrollMembershipArrays:
    """Qdrant's scroll returns the whole payload and Redis rebuilds every array;
    OpenSearch hand-builds one, so a key missing here is a silent divergence
    between backends rather than an error."""

    @pytest.mark.asyncio
    async def test_scroll_returns_all_three_membership_arrays(self, connected_service):
        connected_service.client.search = AsyncMock(
            return_value={
                "hits": {
                    "hits": [
                        {
                            "_id": "doc-1",
                            "sort": ["doc-1"],
                            "_source": {
                                "metadata": {"orgId": "org1"},
                                "page_content": "hello",
                                "connectorIds": ["conn-1"],
                                "recordGroupIds": ["thread-1"],
                                "rootRecordGroupIds": ["channel-1"],
                            },
                        }
                    ]
                }
            }
        )
        result = await connected_service.scroll("my-idx", FilterExpression(), 100)
        payload = result.points[0].payload
        assert payload["connectorIds"] == ["conn-1"]
        assert payload["recordGroupIds"] == ["thread-1"]
        assert payload["rootRecordGroupIds"] == ["channel-1"]

    @pytest.mark.asyncio
    async def test_scroll_membership_arrays_default_to_empty(self, connected_service):
        connected_service.client.search = AsyncMock(
            return_value={"hits": {"hits": [{"_id": "doc-1", "_source": {}}]}}
        )
        result = await connected_service.scroll("my-idx", FilterExpression(), 100)
        assert result.points[0].payload["rootRecordGroupIds"] == []


class TestUpdatePayloadByIds:
    @pytest.mark.asyncio
    async def test_bulk_partial_update_by_id(self, connected_service):
        """update_by_query is search-based and misses unrefreshed documents;
        a bulk update by _id does not."""
        bulk = AsyncMock(return_value=(2, []))
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk):
            await connected_service.update_payload_by_ids(
                "entities", ["p1", "p2"], {"connectorIds": ["c1"], "metadata.level": "1"}, org_id="o1",
            )
        actions = bulk.await_args.args[1]
        assert [(a["_op_type"], a["_index"], a["_id"], a["retry_on_conflict"]) for a in actions] == [
            ("update", "entities", "p1", 3), ("update", "entities", "p2", 3),
        ]
        # The org is checked on the document by the script itself, with no extra read.
        for action in actions:
            assert action["script"]["params"] == {
                "org": "o1", "doc": {"connectorIds": ["c1"], "metadata": {"level": "1"}},
            }
            assert action["script"]["source"] == _MERGE_IF_ORG_SCRIPT
        connected_service.client.mget.assert_not_called()
        assert bulk.await_args.kwargs["refresh"] is False

    @pytest.mark.asyncio
    async def test_a_missing_id_is_ignored(self, connected_service) -> None:
        missing = {"update": {"_id": "gone", "status": 404, "error": {"type": "document_missing_exception"}}}
        bulk = AsyncMock(return_value=(1, [missing]))
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk):
            await connected_service.update_payload_by_ids("entities", ["p1", "gone"], {"connectorIds": ["c1"]}, org_id="o1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [409, 429, 400])
    async def test_any_other_item_error_raises(self, connected_service, status) -> None:
        """Qdrant and Redis raise on a failed write; a dropped item here would
        leave the store believing the membership was written."""
        failed = {"update": {"_id": "p2", "status": status, "error": {"type": "some_exception"}}}
        bulk = AsyncMock(return_value=(1, [failed]))
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk):
            with pytest.raises(RuntimeError, match="1 of 2 point"):
                await connected_service.update_payload_by_ids("entities", ["p1", "p2"], {"connectorIds": ["c1"]}, org_id="o1")

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service):
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=AsyncMock()) as bulk:
            await connected_service.update_payload_by_ids("entities", [], {"x": 1}, org_id="o1")
        bulk.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises(self, connected_service, org) -> None:
        with pytest.raises(OrgRequired):
            await connected_service.update_payload_by_ids("entities", ["p1"], {"x": 1}, org_id=org)


class TestUpdatePayloadsByIdsFence:
    @pytest.mark.asyncio
    async def test_without_a_fence_it_sends_what_update_payload_by_ids_sends(self, connected_service) -> None:
        sent = []
        for call in (
            lambda: connected_service.update_payload_by_ids("entities", ["p1", "p2"], {"connectorIds": ["c1"]}, org_id="o1"),
            lambda: connected_service.update_payloads_by_ids(
                "entities", {"p1": {"connectorIds": ["c1"]}, "p2": {"connectorIds": ["c1"]}}, org_id="o1"),
        ):
            bulk = AsyncMock(return_value=(2, []))
            with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk):
                await call()
            sent.append((bulk.await_args.args[1], bulk.await_args.kwargs))
        assert sent[0] == sent[1]

    @pytest.mark.asyncio
    async def test_a_fence_sends_the_fenced_script_with_the_org_and_the_fence(self, connected_service) -> None:
        bulk = AsyncMock(return_value=(2, []))
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk):
            await connected_service.update_payloads_by_ids("entities", {"p1": {"a": 1}, "p2": {"a": 2}}, org_id="o1", fence=7)
        actions = bulk.await_args.args[1]
        assert [(a["_id"], a["script"]["params"]) for a in actions] == [
            ("p1", {"org": "o1", "doc": {"a": 1}, "fence": 7}), ("p2", {"org": "o1", "doc": {"a": 2}, "fence": 7})]
        assert all(a["script"]["source"] == _FENCED_MERGE_IF_ORG_SCRIPT and a["retry_on_conflict"] == 3 for a in actions)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises_with_a_fence(self, connected_service, org) -> None:
        bulk = AsyncMock(return_value=(0, []))
        with patch("app.services.vector_db.opensearch.opensearch.os_helpers.async_bulk", new=bulk), pytest.raises(OrgRequired):
            await connected_service.update_payloads_by_ids("entities", {"p1": {"x": 1}}, org_id=org, fence=7)
        bulk.assert_not_called()


class TestRetrievePoints:
    @pytest.mark.asyncio
    async def test_uses_realtime_mget_and_skips_missing_docs(self, connected_service):
        connected_service.client.mget = AsyncMock(return_value={"docs": [
            {"_id": "p1", "found": True, "_source": {
                "metadata": {"entityId": "e1"}, "page_content": "Legal",
                "connectorIds": ["c1"], "recordGroupIds": ["g1"],
            }},
            {"_id": "p2", "found": False},
        ]})

        points = await connected_service.retrieve_points("entities", ["p1", "p2"])

        kwargs = connected_service.client.mget.await_args.kwargs
        assert kwargs["index"] == "entities"
        assert kwargs["body"] == {"ids": ["p1", "p2"]}
        assert kwargs["_source_excludes"] == ["dense_embedding"]
        (point,) = points
        assert point.id == "p1"
        assert point.payload["metadata"] == {"entityId": "e1"}
        assert point.payload["connectorIds"] == ["c1"]
        assert point.payload["recordGroupIds"] == ["g1"]
        assert point.payload["page_content"] == "Legal"

    @pytest.mark.asyncio
    async def test_scroll_and_retrieve_build_the_same_payload(self, connected_service):
        source = {"metadata": {"entityId": "e1"}, "page_content": "x", "connectorIds": ["c1"]}
        connected_service.client.search = AsyncMock(return_value={"hits": {"hits": [
            {"_id": "p1", "_source": source, "sort": ["p1"]},
        ]}})
        connected_service.client.mget = AsyncMock(return_value={"docs": [
            {"_id": "p1", "found": True, "_source": source},
        ]})
        from app.services.vector_db.models import FilterExpression

        scrolled = (await connected_service.scroll("entities", FilterExpression(), 10)).points
        retrieved = await connected_service.retrieve_points("entities", ["p1"])

        assert scrolled[0].payload == retrieved[0].payload

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service):
        connected_service.client.mget = AsyncMock()
        assert await connected_service.retrieve_points("entities", []) == []
        connected_service.client.mget.assert_not_called()


class TestFirstClientCheck:
    """The first calls on a loop share one probe, and none is served an unchecked client."""

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_concurrent_first_calls_probe_once_and_share_the_checked_client(
        self, mock_client_cls: MagicMock, os_config: OpenSearchConfig
    ) -> None:
        client = AsyncMock()

        async def slow_info() -> dict[str, dict[str, str]]:
            await asyncio.sleep(0.05)
            return {"version": {"number": "3.0.0"}}

        client.info = AsyncMock(side_effect=slow_info)
        mock_client_cls.return_value = client
        svc = OpenSearchService(os_config)
        await svc.connect()

        first, second = await asyncio.gather(svc._ensure_client(), svc._ensure_client())

        assert first is client and second is client
        client.info.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch")
    async def test_a_caller_waiting_on_a_failed_probe_never_gets_the_closed_client(
        self, mock_client_cls: MagicMock, os_config: OpenSearchConfig
    ) -> None:
        bad, good = AsyncMock(), AsyncMock()

        async def refused() -> None:
            await asyncio.sleep(0.05)
            raise ConnectionError("connection refused")

        bad.info = AsyncMock(side_effect=refused)
        good.info = AsyncMock(return_value={"version": {"number": "3.0.0"}})
        mock_client_cls.side_effect = [bad, good]
        svc = OpenSearchService(os_config)
        await svc.connect()

        results = await asyncio.gather(svc._ensure_client(), svc._ensure_client(), return_exceptions=True)

        assert isinstance(results[0], ConnectionError)
        assert results[1] is good
        bad.close.assert_awaited_once()


class TestDeletesAndUpdatesNeedAnOrg:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["delete_points", "set_payload", "overwrite_payload"])
    async def test_a_filter_without_an_org_raises_before_any_call(self, connected_service, method) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        no_org = FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        blank = FilterExpression(must=[
            FieldCondition(key="metadata.orgId", value=" "), FieldCondition(key="metadata.virtualRecordId", value="vr-1"),
        ])
        for filt in (no_org, blank):
            call = (
                connected_service.delete_points("col", filt) if method == "delete_points"
                else getattr(connected_service, method)("col", {"x": 1}, filt)
            )
            with pytest.raises(OrgRequired):
                await call


class TestPayloadKeepsOrg:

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
    async def test_is_a_realtime_mget_with_the_source_off(self, connected_service) -> None:
        connected_service.client.mget = AsyncMock(return_value={"docs": [
            {"_id": "p1", "found": True},
            {"_id": "p2", "found": False},
        ]})

        assert await connected_service.existing_point_ids("records", ["p1", "p2"]) == {"p1"}

        kwargs = connected_service.client.mget.await_args.kwargs
        assert kwargs == {"index": "records", "body": {"ids": ["p1", "p2"]}, "_source": False}

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, connected_service) -> None:
        connected_service.client.mget = AsyncMock()
        assert await connected_service.existing_point_ids("records", []) == set()
        connected_service.client.mget.assert_not_called()
