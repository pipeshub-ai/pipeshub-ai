"""A check of the collection that began before a drop does not answer for the collection after it."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.models import CollectionConfig, VectorCollectionInfo
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.unit.services.vector_db.test_collection_registry import _make_config_service


@pytest.mark.asyncio
async def test_a_flight_that_read_the_collection_before_a_drop_is_not_joined_after_it() -> None:
    present = {"yes": True}
    gate = asyncio.Event()
    started = asyncio.Event()

    async def info(name: str) -> VectorCollectionInfo:
        saw = present["yes"]
        started.set()
        await gate.wait()
        return VectorCollectionInfo(name=name, exists=saw, dense_dimension=8 if saw else None)

    vdb = AsyncMock()
    vdb.get_collection_info = AsyncMock(side_effect=info)
    registry = CollectionRegistry(
        vector_db_service=vdb, strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()), logger=MagicMock(),
    )
    ctx = RecordContext(org_id="o")
    first = asyncio.ensure_future(registry.ensure_collection(ctx, 8))
    await started.wait()  # the check has read the collection as present
    present["yes"] = False
    registry._existence.invalidate("records")  # the collection is dropped
    second = asyncio.ensure_future(registry.ensure_collection(ctx, 8))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    vdb.create_collection.assert_awaited()  # the caller after the drop made its own check and recreated it
    assert registry._existence.matches_dimension("records", 8)


@pytest.mark.asyncio
async def test_callers_of_two_organisations_do_not_share_a_flight() -> None:
    """A provider that scopes collections per organisation answers get_collection_info for the calling org only."""
    gate = asyncio.Event()

    async def info(name: str) -> VectorCollectionInfo:
        await gate.wait()
        return VectorCollectionInfo(name=name, exists=True, dense_dimension=8)

    vdb = AsyncMock()
    vdb.get_collection_info = AsyncMock(side_effect=info)
    registry = CollectionRegistry(
        vector_db_service=vdb, strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()), logger=MagicMock(),
    )
    first = asyncio.ensure_future(registry.ensure_collection(RecordContext(org_id="org-a"), 8))
    second = asyncio.ensure_future(registry.ensure_collection(RecordContext(org_id="org-b"), 8))
    third = asyncio.ensure_future(registry.ensure_collection(RecordContext(org_id="org-a"), 8))
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(first, second, third)
    assert vdb.get_collection_info.await_count == 2  # one per organisation; the two callers of org-a shared theirs


@pytest.mark.asyncio
async def test_drain_refreshes_returns_when_the_refresh_tasks_are_already_done() -> None:
    vdb = AsyncMock()
    vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=True, dense_dimension=8))
    registry = CollectionRegistry(
        vector_db_service=vdb, strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()), logger=MagicMock(),
    )
    done = asyncio.ensure_future(asyncio.sleep(0))
    await done
    registry._refreshes.add(done)  # finished, and its done-callback has not removed it from the set
    await asyncio.wait_for(registry.drain_refreshes(), timeout=5)
    assert not registry._refreshes
