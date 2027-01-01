"""The existence cache's expiry must not stampede the vector store or the manifest.

When the 60 s entry for a collection expired, every record in flight (32 light slots) fell through to the
slow path at once: each read the collection, re-checked the payload indexes and queued behind the manifest
lock for a fresh read of the key-value store. On a loaded store that is a stall of tens of seconds,
repeating every minute and hitting all slots together. One caller now refreshes (single flight), and the
others go on with the entry they have, whose width they have already checked.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.models import CollectionConfig, VectorCollectionInfo
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.unit.services.vector_db.test_collection_registry import _make_config_service

CALLERS = 32


def _registry(dimension: int = 768, delay: float = 0.05) -> tuple[CollectionRegistry, AsyncMock]:
    vdb = AsyncMock()

    async def info(name: str) -> VectorCollectionInfo:
        await asyncio.sleep(delay)
        return VectorCollectionInfo(name=name, exists=True, dense_dimension=dimension)

    vdb.get_collection_info = AsyncMock(side_effect=info)
    registry = CollectionRegistry(
        vector_db_service=vdb,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()),
        logger=MagicMock(),
    )
    return registry, vdb


def _expire(registry: CollectionRegistry) -> None:
    for name, entry in list(registry._existence._entries.items()):
        registry._existence._entries[name] = type(entry)(checked_at=entry.checked_at - 3600, dimension=entry.dimension)


@pytest.mark.asyncio
async def test_a_cold_cache_with_many_callers_reads_the_collection_once() -> None:
    registry, vdb = _registry()
    ctx = RecordContext(org_id="org-1")
    names = await asyncio.gather(*[registry.ensure_collection(ctx, 768) for _ in range(CALLERS)])
    assert set(names) == {"records"}
    assert vdb.get_collection_info.await_count == 1


@pytest.mark.asyncio
async def test_expiry_with_many_callers_refreshes_once_and_nobody_waits_for_it() -> None:
    registry, vdb = _registry(delay=0.0)
    ctx = RecordContext(org_id="org-1")
    await registry.ensure_collection(ctx, 768)
    vdb.get_collection_info.reset_mock()
    gate = asyncio.Event()

    async def held(name: str) -> VectorCollectionInfo:
        await gate.wait()  # the refresh does not finish until the callers have
        return VectorCollectionInfo(name=name, exists=True, dense_dimension=768)

    vdb.get_collection_info = AsyncMock(side_effect=held)
    _expire(registry)

    names = await asyncio.wait_for(asyncio.gather(*[registry.ensure_collection(ctx, 768) for _ in range(CALLERS)]), timeout=30)

    assert set(names) == {"records"}  # every caller answered while the refresh was still held open
    gate.set()
    await registry.drain_refreshes()
    assert vdb.get_collection_info.await_count == 1


@pytest.mark.asyncio
async def test_a_refresh_of_a_recorded_collection_lists_no_keys() -> None:
    """A listing scans the whole keyspace on Redis: on a loaded store it timed out, and the refresh failed with it."""
    registry, _ = _registry(delay=0.0)
    ctx = RecordContext(org_id="org-1")
    await registry.ensure_collection(ctx, 768)
    listing = registry.manifest_store.config_service.list_keys_in_directory
    listing.reset_mock()
    listing.side_effect = ConnectionError("the configuration store did not answer in time")
    _expire(registry)

    await registry.ensure_collection(ctx, 768)
    await registry.drain_refreshes()

    listing.assert_not_awaited()
    assert registry._existence.matches_dimension("records", 768)  # the refresh succeeded and renewed the entry


@pytest.mark.asyncio
async def test_an_expired_entry_of_another_width_is_not_served() -> None:
    registry, _ = _registry(dimension=768)
    ctx = RecordContext(org_id="org-1")
    await registry.ensure_collection(ctx, 768)
    _expire(registry)
    with pytest.raises(VectorStoreError):
        await registry.ensure_collection(ctx, 1024)


@pytest.mark.asyncio
async def test_a_refresh_that_finds_the_collection_gone_drops_the_entry() -> None:
    registry, vdb = _registry()
    ctx = RecordContext(org_id="org-1")
    await registry.ensure_collection(ctx, 768)
    _expire(registry)
    vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=False))
    await registry.ensure_collection(ctx, 768)  # served from the expired entry; the refresh runs behind it
    await registry.drain_refreshes()
    # the refresh found no collection and created it again (the slow path); the entry is current, not left stale
    assert registry._existence.matches_dimension("records", 768)
    vdb.create_collection.assert_awaited()


@pytest.mark.asyncio
async def test_a_failed_refresh_drops_the_entry_so_the_next_caller_checks_for_itself() -> None:
    registry, vdb = _registry()
    ctx = RecordContext(org_id="org-1")
    await registry.ensure_collection(ctx, 768)
    _expire(registry)
    vdb.get_collection_info = AsyncMock(side_effect=RuntimeError("store down"))
    await registry.ensure_collection(ctx, 768)
    await registry.drain_refreshes()
    with pytest.raises(Exception, match="store down|Failed"):
        await registry.ensure_collection(ctx, 768)
