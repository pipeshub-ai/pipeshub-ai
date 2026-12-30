"""Payload indexes: each store says which already exist, the registry creates only the missing ones, and a failure backs off."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest

from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import (
    CollectionRegistry,
    _IndexRetryBackoff,
)
from app.services.vector_db.const.const import (
    CONTENT_REV_FIELD,
    EMBED_KEY_FIELD,
    PAYLOAD_KEYWORD_INDEXES,
)
from app.services.vector_db.models import (
    CollectionConfig,
    SearchFailureKind,
    VectorCollectionInfo,
)
from app.services.vector_db.search_retry import (
    VectorSearchUnavailableError,
    store_unavailable,
)
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.unit.services.vector_db.test_collection_registry import _make_config_service


@pytest.fixture(autouse=True)
def _scope_fields_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Written for the membership arrays and the base index set alone; scope fields (on by default) add a scope write per sync and their
    # own indexes, covered in tests/permissions and test_scope_fields_*.
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", False)


ALL = frozenset(f for f, _ in PAYLOAD_KEYWORD_INDEXES)
FENCE = frozenset({CONTENT_REV_FIELD, EMBED_KEY_FIELD})
CTX = RecordContext(org_id="org-1")


class _Store:
    """A store double that remembers which indexes exist and can be made to time out."""

    def __init__(self, indexed: frozenset[str] = frozenset(), *, can_tell: bool = True) -> None:
        self.indexed = set(indexed)
        self.can_tell = can_tell
        self.down = False
        self.read_error: BaseException | None = None
        self.created: list[str] = []
        self.vdb = AsyncMock()
        self.vdb.get_collection_info = AsyncMock(
            side_effect=lambda name: VectorCollectionInfo(name=name, exists=True, dense_dimension=8)
        )
        self.vdb.transient_search_error = MagicMock(return_value=None)
        self.vdb.create_index = AsyncMock(side_effect=self._create)
        self.vdb.existing_payload_indexes = AsyncMock(side_effect=self._existing)

    async def _create(self, collection_name: str, field_name: str, field_schema: dict) -> None:
        self.created.append(field_name)
        if self.down:
            raise TimeoutError("deadline exceeded")
        self.indexed.add(field_name)

    async def _existing(self, name: str, fields: dict) -> frozenset[str] | None:
        if self.read_error is not None:
            raise self.read_error
        return frozenset(self.indexed & set(fields)) if self.can_tell else None


def _registry(store: _Store) -> tuple[CollectionRegistry, list[float]]:
    registry = CollectionRegistry(
        vector_db_service=store.vdb,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()),
        logger=MagicMock(),
    )
    now = [0.0]
    registry._index_retry._clock = lambda: now[0]
    registry._index_retry._jitter = 0.0  # exact times below; jitter has its own test
    registry._indexed._clock = lambda: now[0]
    return registry, now


async def _settle(registry: CollectionRegistry) -> None:
    await asyncio.gather(*list(registry._index_retries.values()))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


async def test_indexes_that_exist_are_not_created_again() -> None:
    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == []
    assert registry.fence_ready("records")


async def test_only_the_missing_indexes_are_created() -> None:
    store = _Store(indexed=ALL - {CONTENT_REV_FIELD})
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == [CONTENT_REV_FIELD]


async def test_a_store_that_cannot_tell_gets_every_index_created() -> None:
    store = _Store(can_tell=False)
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert set(store.created) == ALL


async def test_a_collection_seen_complete_is_not_read_again_when_its_existence_is_rechecked() -> None:
    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    registry._existence.invalidate("records")  # what the TTL expiry does
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.vdb.existing_payload_indexes.await_count == 1


async def test_a_complete_observation_expires_so_a_recreated_collection_gets_its_indexes() -> None:
    """Dropped and made again under the same name and width while this process was not looking: once the observation
    expires, the next ensure reads the store again and creates what the new collection lacks."""
    store = _Store(indexed=ALL)
    registry, now = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    store.indexed.clear()  # the replacement has none of them
    registry._existence.invalidate("records")
    now[0] += 599
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == []  # still within the observation's lifetime: no read, no create
    registry._existence.invalidate("records")
    now[0] += 2
    await registry.ensure_collection(CTX, embedding_size=8)
    assert set(store.created) == ALL


async def test_an_ensure_that_a_reset_overtook_records_nothing() -> None:
    """An invalidation while the ensure awaits the store: the indexes it proves belong to the collection that is gone, so
    it neither records them complete nor turns the fence on; the next ensure checks the replacement again."""
    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    reads = 0

    async def existing(name: str, fields: dict) -> frozenset[str]:
        nonlocal reads
        reads += 1
        if reads == 1:
            registry.invalidate(name)  # what a "collection not found" from another write does meanwhile
        return frozenset(store.indexed & set(fields))

    store.vdb.existing_payload_indexes = AsyncMock(side_effect=existing)
    registry._fence_missing.add("records")
    await registry._ensure_payload_indexes("records")
    assert registry.fence_ready("records") is False
    assert not registry._indexed.covers("records", ALL)
    await registry._ensure_payload_indexes("records")
    assert reads == 2 and registry.fence_ready("records") and registry._indexed.covers("records", ALL)


async def test_an_ensure_during_a_drop_leaves_no_observation_for_the_replacement() -> None:
    """An ensure that runs while the delete is awaited reads the old collection's indexes and records them; the drop
    forgets them again once the collection is gone, so the replacement is checked rather than taken as indexed."""
    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    registry._pins = lambda: AsyncMock()  # type: ignore[method-assign]  # epochs are not what this test is about

    async def delete_collection(name: str) -> None:
        await registry._ensure_payload_indexes(name)  # a write that missed the existence cache meanwhile
        assert registry._indexed.covers(name, ALL)  # recorded against the collection being dropped

    store.vdb.delete_collection = AsyncMock(side_effect=delete_collection)
    await registry._drop("records")
    assert not registry._indexed.covers("records", ALL)


async def test_a_failure_a_reset_overtook_starts_no_backoff() -> None:
    store = _Store()
    store.down = True
    registry, _ = _registry(store)

    async def existing(name: str, fields: dict) -> frozenset[str]:
        registry.invalidate(name)
        return frozenset()

    store.vdb.existing_payload_indexes = AsyncMock(side_effect=existing)
    await registry._ensure_payload_indexes("records")
    assert not registry._index_retry.failing("records")


async def test_a_timeout_stops_the_creates_and_leaves_the_fence_unproven() -> None:
    store = _Store()
    store.down = True
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert len(store.created) == 1  # not one full store timeout per field
    assert registry.fence_ready("records") is False


async def test_a_store_out_of_reach_on_the_read_creates_nothing_and_leaves_the_fence_unproven() -> None:
    store = _Store()
    store.read_error = ConnectionError("refused")
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == []
    assert registry.fence_ready("records") is False


async def test_a_read_that_fails_for_another_reason_sends_nothing_to_an_existing_collection() -> None:
    # Re-sent without its placement, an index that exists on disk would move to memory, so an existing collection
    # whose indexes cannot be read gets no creates; the backoff tries again.
    store = _Store()
    store.read_error = ValueError("unexpected reply")
    registry, now = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == []
    assert registry.fence_ready("records") is False
    store.read_error = None
    now[0] += 3600
    await registry._retry_payload_indexes("records")
    assert set(store.created) == ALL
    assert registry.fence_ready("records")


async def test_a_new_collection_whose_read_fails_still_gets_every_index_with_its_placement() -> None:
    store = _Store()
    store.read_error = ValueError("unexpected reply")
    registry, _ = _registry(store)
    await registry._ensure_payload_indexes("records", new_collection=True)
    assert set(store.created) == ALL
    schemas = [c.kwargs["field_schema"] for c in store.vdb.create_index.await_args_list]
    assert all(s.get("on_disk") is True for s in schemas if s.get("type") == "keyword")


async def test_a_failing_fence_is_retried_after_its_backoff_in_the_background_not_on_every_write() -> None:
    store = _Store()
    store.down = True
    registry, now = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    assert registry.fence_ready("records") is False
    store.created.clear()

    for _ in range(20):  # cached writes inside the backoff do not touch the indexes
        await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == [] and not registry._index_retries

    registry._existence.invalidate("records")  # the existence TTL ran out: the write still does not wait for the indexes
    await registry.ensure_collection(CTX, embedding_size=8)
    assert store.created == [] and not registry._index_retries

    now[0] = 61.0
    store.down = False
    gate = asyncio.Event()
    create = store.vdb.create_index.side_effect

    async def held(*args, **kwargs) -> None:
        await gate.wait()
        await create(*args, **kwargs)

    store.vdb.create_index.side_effect = held
    await registry.ensure_collection(CTX, embedding_size=8)  # returns while the retry is still waiting on the store
    await registry.ensure_collection(CTX, embedding_size=8)  # one retry at a time
    assert len(registry._index_retries) == 1
    gate.set()
    await _settle(registry)
    assert registry.fence_ready("records")
    assert set(store.created) == ALL


async def test_each_failed_retry_doubles_the_wait() -> None:
    store = _Store()
    store.down = True
    registry, now = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)  # failure 1: next at 60

    now[0] = 61.0
    await registry.ensure_collection(CTX, embedding_size=8)
    await _settle(registry)  # failure 2: next at 61 + 120
    attempts = len(store.created)

    now[0] = 170.0
    await registry.ensure_collection(CTX, embedding_size=8)
    assert len(store.created) == attempts and not registry._index_retries
    now[0] = 182.0
    await registry.ensure_collection(CTX, embedding_size=8)
    await _settle(registry)
    assert len(store.created) == attempts + 1


def test_the_backoff_is_capped_and_cleared_by_a_success() -> None:
    now = [0.0]
    backoff = _IndexRetryBackoff(base_seconds=60, max_seconds=900, clock=lambda: now[0], jitter=0.0)
    for _ in range(10):
        backoff.failed("c")
    assert not backoff.due("c")
    now[0] = 900.0
    assert backoff.due("c")
    backoff.succeeded("c")
    assert not backoff.failing("c") and backoff.due("c")


async def test_a_recreated_collection_gets_its_indexes_again() -> None:
    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    await registry.ensure_collection(CTX, embedding_size=8)
    store.indexed.clear()
    store.vdb.get_collection_info = AsyncMock(
        side_effect=lambda name: VectorCollectionInfo(name=name, exists=False)
    )
    registry.invalidate("records")
    registry._indexed.record("records", ALL)  # a stale memory must not survive the create path
    await registry.ensure_collection(CTX, embedding_size=8)
    assert set(store.created) == ALL


# ---------------------------------------------------------------------------
# store_unavailable
# ---------------------------------------------------------------------------


def _svc(kind: SearchFailureKind | None = None) -> MagicMock:
    svc = MagicMock()
    svc.transient_search_error = MagicMock(return_value=kind)
    return svc


def test_store_unavailable_reads_the_cause_chain() -> None:
    try:
        try:
            raise TimeoutError("deadline")
        except TimeoutError as inner:
            raise RuntimeError("Failed to store batch") from inner
    except RuntimeError as outer:
        assert store_unavailable(_svc(), outer) is SearchFailureKind.TIMEOUT


def test_store_unavailable_asks_the_provider_about_its_client_errors() -> None:
    assert store_unavailable(_svc(SearchFailureKind.UNAVAILABLE), RuntimeError("grpc")) is SearchFailureKind.UNAVAILABLE
    assert store_unavailable(_svc(), VectorSearchUnavailableError(SearchFailureKind.TIMEOUT, "c")) is SearchFailureKind.TIMEOUT


def test_a_bug_or_a_bad_request_is_not_an_outage() -> None:
    assert store_unavailable(_svc(), ValueError("bad filter")) is None
    try:
        try:
            raise ConnectionError("down")
        except ConnectionError as inner:
            raise KeyError("payload") from inner
    except KeyError as bug:
        assert store_unavailable(_svc(), bug) is None


# ---------------------------------------------------------------------------
# Each store's answer
# ---------------------------------------------------------------------------

FIELDS = {
    CONTENT_REV_FIELD: {"type": "keyword"},
    EMBED_KEY_FIELD: {"type": "keyword"},
    "connectorIds": {"type": "keyword"},
    "scopeFieldsVersion": {"type": "integer"},
}


async def test_qdrant_reads_the_payload_schema_and_counts_only_the_asked_type() -> None:
    from qdrant_client.http.models import PayloadIndexInfo, PayloadSchemaType

    from app.services.vector_db.qdrant.qdrant import QdrantService

    svc = QdrantService.__new__(QdrantService)
    svc.client = MagicMock()
    svc.client.get_collection = AsyncMock(return_value=SimpleNamespace(payload_schema={
        CONTENT_REV_FIELD: PayloadIndexInfo(data_type=PayloadSchemaType.KEYWORD, points=3),
        "connectorIds": PayloadIndexInfo(data_type=PayloadSchemaType.TEXT, points=3),
        "scopeFieldsVersion": PayloadIndexInfo(data_type=PayloadSchemaType.INTEGER, points=3),
    }))
    assert await svc.existing_payload_indexes("records", FIELDS) == {CONTENT_REV_FIELD, "scopeFieldsVersion"}


async def test_qdrant_a_missing_collection_indexes_nothing_and_an_outage_raises() -> None:
    from qdrant_client.http.exceptions import UnexpectedResponse

    from app.services.vector_db.qdrant.qdrant import QdrantService

    svc = QdrantService.__new__(QdrantService)
    svc.client = MagicMock()
    svc.client.get_collection = AsyncMock(
        side_effect=UnexpectedResponse(status_code=404, reason_phrase="Not Found", content=b"Not found", headers=None)
    )
    assert await svc.existing_payload_indexes("records", FIELDS) == frozenset()

    class _Deadline(grpc.aio.AioRpcError):
        def __init__(self) -> None:
            super().__init__(grpc.StatusCode.DEADLINE_EXCEEDED, grpc.aio.Metadata(), grpc.aio.Metadata(), "Deadline Exceeded")

    svc.client.get_collection = AsyncMock(side_effect=_Deadline())
    with pytest.raises(grpc.aio.AioRpcError):
        await svc.existing_payload_indexes("records", FIELDS)


async def test_opensearch_reads_the_mapping_with_the_type_create_index_gives() -> None:
    from app.services.vector_db.opensearch.opensearch import OpenSearchService

    svc = OpenSearchService.__new__(OpenSearchService)
    svc._assert_connected = AsyncMock()
    svc.client = MagicMock()
    svc.client.indices.get_mapping = AsyncMock(return_value={"records-v2": {"mappings": {"properties": {
        "metadata": {"type": "object", "properties": {"contentRev": {"type": "keyword"}, "embedKey": {"type": "text"}}},
        "connectorIds": {"type": "keyword"},
        "scopeFieldsVersion": {"type": "long"},
    }}}})
    assert await svc.existing_payload_indexes("records", FIELDS) == {CONTENT_REV_FIELD, "connectorIds", "scopeFieldsVersion"}


async def test_redis_reads_ft_info_by_hash_alias_and_type() -> None:
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    svc = RedisVectorService.__new__(RedisVectorService)
    svc.client = MagicMock()
    attrs = [
        [b"identifier", b"metadata_contentRev", b"attribute", b"metadata_contentRev", b"type", b"TAG", b"SEPARATOR", b","],
        [b"identifier", b"metadata_embedKey", b"attribute", b"metadata_embedKey", b"type", b"TEXT", b"WEIGHT", b"1"],
        [b"identifier", b"scopeFieldsVersion", b"attribute", b"scopeFieldsVersion", b"type", b"NUMERIC"],
    ]
    svc.client.execute_command = AsyncMock(return_value=[b"index_name", b"records_idx", b"attributes", attrs])
    assert await svc.existing_payload_indexes("records", FIELDS) == {CONTENT_REV_FIELD, "scopeFieldsVersion"}
    svc.client.execute_command.assert_awaited_once_with("FT.INFO", "records_idx")


async def test_redis_a_missing_index_indexes_nothing() -> None:
    from redis.exceptions import ResponseError

    from app.services.vector_db.redis.redis_vector import RedisVectorService

    svc = RedisVectorService.__new__(RedisVectorService)
    svc.client = MagicMock()
    svc.client.execute_command = AsyncMock(side_effect=ResponseError("Unknown index name"))
    assert await svc.existing_payload_indexes("records", FIELDS) == frozenset()


async def test_pgvector_has_every_index_its_schema_fixes() -> None:
    from app.services.vector_db.pgvector.pgvector import PgVectorService

    svc = PgVectorService.__new__(PgVectorService)
    assert await svc.existing_payload_indexes("records", FIELDS) == frozenset(FIELDS)


async def test_the_interface_default_is_unknown() -> None:
    from app.services.vector_db.interface.vector_db import IVectorDBService

    assert await IVectorDBService.existing_payload_indexes(MagicMock(), "records", FIELDS) is None
