"""``CollectionType.MEMORY`` in the managed collection path (MEM-V2 V1.3).

One memory collection per deployment, whatever the records strategy: memory has no connector, so a strategy that names
records collections by connector must not be asked to name it. The registry gives it the memory payload indexes (Redis
refuses a filter on a field its index lacks), and a model-change rebuild drops it (it is a projection, refilled by the
memory reconciler), moving its epoch so a half-built index reads as rebuilding.
"""

from unittest.mock import AsyncMock

import pytest

from app.services.vector_db.collection_epoch import CollectionEpochs
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.const.const import ORG_ID_FIELD
from app.services.vector_db.memory_fields import (
    MEMORY_ITEM_ID_FIELD,
    MEMORY_OWNER_ID_FIELD,
    MEMORY_PARTITION_KEY_FIELD,
    MEMORY_SCOPE_FIELD,
    MEMORY_STATUS_FIELD,
)
from app.services.vector_db.models import VectorCollectionInfo
from app.services.vector_db.strategies.per_connector_type import (
    PerConnectorTypeStrategy,
)
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import QueryContext, RecordContext
from tests.unit.services.vector_db.test_collection_registry import (
    _make_config_service,
    _make_registry,
    _make_vdb,
)

MEMORY_FIELDS = {MEMORY_PARTITION_KEY_FIELD, MEMORY_OWNER_ID_FIELD, MEMORY_ITEM_ID_FIELD, MEMORY_SCOPE_FIELD, MEMORY_STATUS_FIELD}


def _vdb() -> AsyncMock:
    created: set[str] = set()
    vdb = AsyncMock()

    async def info(collection_name: str) -> VectorCollectionInfo:
        present = collection_name in created
        return VectorCollectionInfo(name=collection_name, exists=present, dense_dimension=8 if present else None)

    async def create(collection_name: str, config: object) -> None:
        created.add(collection_name)

    async def drop(collection_name: str) -> None:
        created.discard(collection_name)

    vdb.get_collection_info = AsyncMock(side_effect=info)
    vdb.create_collection = AsyncMock(side_effect=create)
    vdb.delete_collection = AsyncMock(side_effect=drop)
    vdb.existing_payload_indexes = AsyncMock(return_value=frozenset())
    return vdb


@pytest.mark.parametrize("strategy", [SingleCollectionStrategy(), PerConnectorTypeStrategy()])
def test_memory_has_one_collection_whatever_the_records_strategy(strategy) -> None:
    registry = _make_registry(strategy=strategy)
    ctx = RecordContext(org_id="org-1", collection_type=CollectionType.MEMORY)
    assert registry.resolve_write_collection(ctx) == "memory"


@pytest.mark.parametrize("strategy", [SingleCollectionStrategy(), PerConnectorTypeStrategy()])
@pytest.mark.asyncio
async def test_memory_reads_resolve_to_the_same_collection(strategy) -> None:
    registry = _make_registry(strategy=strategy, vector_db_service=_make_vdb(exists=True, dimension=8, name="memory"))
    names = await registry.resolve_for_query(QueryContext(org_id="org-1", collection_type=CollectionType.MEMORY))
    assert names == ["memory"]


@pytest.mark.asyncio
async def test_the_memory_collection_gets_the_memory_payload_indexes_and_records_do_not() -> None:
    vdb = _vdb()
    registry = _make_registry(vector_db_service=vdb)

    await registry.ensure_collection(RecordContext(org_id="org-1", collection_type=CollectionType.MEMORY, embedding_model="m"), 8)
    await registry.ensure_collection(RecordContext(org_id="org-1", embedding_model="m"), 8)

    by_collection: dict[str, set[str]] = {}
    for call in vdb.create_index.await_args_list:
        by_collection.setdefault(call.kwargs["collection_name"], set()).add(call.kwargs["field_name"])
    assert MEMORY_FIELDS | {ORG_ID_FIELD} <= by_collection["memory"]
    assert not MEMORY_FIELDS & by_collection["records"]


@pytest.mark.asyncio
async def test_the_manifest_names_the_memory_collection_as_memory() -> None:
    registry = _make_registry(vector_db_service=_vdb())
    await registry.ensure_collection(RecordContext(org_id="org-1", collection_type=CollectionType.MEMORY, embedding_model="m"), 8)
    managed = {m.name: m.collection_type for m in await registry.list_managed_collections(fresh=True)}
    assert managed == {"memory": CollectionType.MEMORY.value}


@pytest.mark.asyncio
async def test_a_model_change_drops_the_memory_projection_and_moves_its_epoch() -> None:
    vdb = _vdb()
    config = _make_config_service()
    registry = _make_registry(vector_db_service=vdb, config_service=config)
    await registry.ensure_collection(RecordContext(org_id="org-1", embedding_model="old"), 8)
    await registry.ensure_collection(RecordContext(org_id="org-1", collection_type=CollectionType.MEMORY, embedding_model="old"), 8)
    epochs = CollectionEpochs(config, None)
    before = (await epochs.capture("memory")).token

    recreated = await registry.recreate_records_collections(records_dimension=16, embedding_model="new")

    assert recreated == ["records"]
    assert "memory" not in {m.name for m in await registry.list_managed_collections(fresh=True)}
    assert any(c.args == ("memory",) or c.kwargs.get("collection_name") == "memory" for c in vdb.delete_collection.await_args_list)
    assert await epochs.current("memory") != before
    # The next projector write creates it again for the new model.
    await registry.ensure_collection(RecordContext(org_id="org-1", collection_type=CollectionType.MEMORY, embedding_model="new"), 16)
