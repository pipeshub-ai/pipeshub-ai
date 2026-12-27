"""A rebuild drops the records collections of a strategy that is no longer the persisted one."""

import pytest

from app.services.vector_db.collection_manifest import ManagedCollection
from tests.unit.services.vector_db.test_collection_registry import (
    _make_registry,
    _make_vdb,
)


def _entry(name: str, strategy: str, collection_type: str = "records") -> ManagedCollection:
    return ManagedCollection(name=name, collection_type=collection_type, embedding_dimension=768, strategy_name=strategy)


async def _registry_with(*entries: ManagedCollection):  # noqa: ANN202
    vdb = _make_vdb()
    registry = _make_registry(vector_db_service=vdb)
    for entry in entries:
        await registry.manifest_store.record(entry)
    return registry, vdb


@pytest.mark.asyncio
async def test_records_collections_of_a_retired_strategy_are_dropped_and_forgotten() -> None:
    registry, vdb = await _registry_with(_entry("records", "single"), _entry("records_slack", "per_connector_type"))

    recreated = await registry.recreate_records_collections(records_dimension=1024, current_strategy="single")

    assert recreated == ["records"]
    assert sorted(c.args[0] for c in vdb.delete_collection.await_args_list) == ["records", "records_slack"]
    assert [c.kwargs["collection_name"] for c in vdb.create_collection.await_args_list] == ["records"]
    managed = {e.name: e for e in await registry.list_managed_collections(fresh=True)}
    assert set(managed) == {"records"}
    assert managed["records"].embedding_dimension == 1024


@pytest.mark.asyncio
async def test_without_the_current_strategy_every_records_collection_is_recreated() -> None:
    """The model-change path passes no strategy: a model change never changes it."""
    registry, vdb = await _registry_with(_entry("records", "single"), _entry("records_slack", "per_connector_type"))

    recreated = await registry.recreate_records_collections(records_dimension=1024)

    assert sorted(recreated) == ["records", "records_slack"]
    assert vdb.create_collection.await_count == 2
    assert {e.name for e in await registry.list_managed_collections(fresh=True)} == {"records", "records_slack"}


@pytest.mark.asyncio
async def test_other_collection_types_and_entries_without_a_strategy_are_kept() -> None:
    entities = _entry("entities", "per_connector_type", collection_type="entities")
    registry, vdb = await _registry_with(_entry("records", ""), entities)

    recreated = await registry.recreate_records_collections(records_dimension=1024, current_strategy="single")

    assert recreated == ["records"]
    assert [c.args[0] for c in vdb.delete_collection.await_args_list] == ["records"]
    managed = {e.name: e for e in await registry.list_managed_collections(fresh=True)}
    assert managed["entities"] == entities
    assert managed["records"].strategy_name == "single"
