"""A connector purge deletes its exclusive points a slice at a time and releases each slice's mapping rows as it goes.

One filter-wide delete of a large connector holds the vector store's update lock for minutes, and every read of the collection waits
behind it. A slice is at most 100 virtual records and, unless one record alone holds more, ``PURGE_SLICE_MAX_POINTS`` points.
"""
from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio

from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import EmbeddingDeletionError
from app.modules.indexing import run as run_mod
from app.services.vector_db.models import CollectionConfig
from app.services.vector_db.strategy import DeleteAction, DeleteContext, DeleteScope
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vrid_race_world import COLL, CONN_X, ORG, World, bind_leases


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    bind_leases(monkeypatch, "local")
    w = World(InMemoryVectorDBService())
    await w.db.create_collection(COLL, CollectionConfig(embedding_size=2))
    w.pipeline.collection_registry.resolve_delete_scope = _filtered_scope
    return w


async def _filtered_scope(_ctx: DeleteContext) -> DeleteScope:
    return DeleteScope(action=DeleteAction.FILTERED_DELETE, collection_names=[COLL], filter_field="connectorIds", filter_values=[CONN_X])


def _record_slices(world: World) -> list[tuple[list[str], int]]:
    """(virtual record ids, points matched) of every delete that names virtual records."""
    slices: list[tuple[list[str], int]] = []
    delete = world.db.delete_points

    async def recording(collection_name: str, filter: Any, refresh: bool = False) -> None:  # noqa: A002, ANN401
        ids = next((c.values for c in filter.must if c.key.endswith("virtualRecordId") and c.values), None)
        if ids is not None:
            slices.append((list(ids), await world.db.count_points(collection_name, filter)))
        await delete(collection_name=collection_name, filter=filter, refresh=refresh)

    world.db.delete_points = recording  # type: ignore[method-assign]
    return slices


def _record_releases(world: World) -> list[str]:
    released: list[str] = []
    forget = world.pipeline._forget_virtual_record_mappings

    async def recording(ids: Any, **kw: Any) -> Any:  # noqa: ANN401
        released.extend(ids)
        return await forget(ids, **kw)

    world.pipeline._forget_virtual_record_mappings = recording  # type: ignore[method-assign]
    return released


async def _purge(world: World) -> dict[str, Any]:
    with for_org(ORG, job="t"):
        return await world.pipeline.purge_connector(DeleteContext(org_id=ORG, connector_id=CONN_X))


async def test_a_large_connector_is_purged_in_slices_and_every_row_released(world: World) -> None:
    vrids = [f"vr-{i:04d}" for i in range(1_500)]
    for vrid in vrids:
        await world.add_virtual_record(vrid, points=4)
    slices = _record_slices(world)

    result = await _purge(world)

    assert result["success"] is True
    assert world.db.collections[COLL] == {}
    assert world.graph.mapping.isdisjoint(vrids), "every row was released by its slice"
    assert len(slices) >= 15
    assert all(len(ids) <= run_mod.QDRANT_BULK_DELETE_BATCH_SIZE for ids, _ in slices)


async def test_a_slice_is_cut_to_the_point_cap(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_mod, "PURGE_SLICE_MAX_POINTS", 10)
    await world.add_virtual_record("vr-big", points=30)
    for i in range(12):
        await world.add_virtual_record(f"vr-{i:02d}", points=2)
    slices = _record_slices(world)

    await _purge(world)

    assert world.db.collections[COLL] == {}
    assert all(points <= 10 or len(ids) == 1 for ids, points in slices), slices
    assert (["vr-big"], 30) in slices, "a record over the cap alone is still deleted, by itself"


async def test_a_failure_mid_purge_raises_and_the_retry_finishes_without_releasing_twice(world: World) -> None:
    vrids = [f"vr-{i:04d}" for i in range(350)]
    for vrid in vrids:
        await world.add_virtual_record(vrid, points=2)
    released = _record_releases(world)
    delete = world.db.delete_points
    calls = 0

    async def fail_third(collection_name: str, filter: Any, refresh: bool = False) -> None:  # noqa: A002, ANN401
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("vector store went away")
        await delete(collection_name=collection_name, filter=filter, refresh=refresh)

    world.db.delete_points = fail_third  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await _purge(world)
    assert world.db.collections[COLL], "the event failed with points left, so it is retried, not acked"

    world.db.delete_points = delete  # type: ignore[method-assign]
    await _purge(world)

    assert world.db.collections[COLL] == {}
    assert world.graph.mapping.isdisjoint(vrids)
    assert sorted(released) == sorted(vrids), "each row released exactly once across both runs"


async def test_past_its_time_bound_the_purge_raises_instead_of_acking(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_mod, "PURGE_SLICES_MAX_SECONDS", -1)
    await world.add_virtual_record("vr-a", points=2)

    with pytest.raises(EmbeddingDeletionError):
        await _purge(world)

    assert world.points_of("vr-a")
    assert "vr-a" in world.graph.mapping


async def test_a_store_that_pages_a_records_points_together_still_fills_its_slices(world: World) -> None:
    """Point ids here sort record by record, as Redis returns them: a page of 500 shows only 10 records of 50 points. A slice is
    gathered across pages, not from one page, or the purge takes ten times the slices."""
    vrids = [f"vr-{i:04d}" for i in range(250)]
    for vrid in vrids:
        await world.add_virtual_record(vrid, points=50)
    slices = _record_slices(world)

    await _purge(world)

    assert world.db.collections[COLL] == {}
    assert world.graph.mapping.isdisjoint(vrids)
    assert [len(ids) for ids, _ in slices] == [100, 100, 50], [len(ids) for ids, _ in slices]
