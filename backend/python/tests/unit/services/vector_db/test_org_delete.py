"""An erased org's vectors: its own collection is dropped whole, shared collections lose only its points, and the count
sees what is left."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from opensearchpy.exceptions import NotFoundError

from app.modules.record_index.memory_writer import InMemoryIndexWriter
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.opensearch.record_index import OpenSearchRecordIndexWriter
from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors
from app.services.vector_db.record_index import WriteOutcome, stale_marker_scope
from app.services.vector_db.strategy import (
    CollectionStrategy,
    IncompleteCollectionContext,
)
from tests.unit.modules.record_index.conformance import doc

pytestmark = pytest.mark.asyncio

A, B = "507f1f77bcf86cd799439011", "507f1f77bcf86cd799439012"


class _RecordIndex:
    """The record index: one document per record of each org, outside the registry's collections."""

    def __init__(self, docs: dict[str, int], status: str = "completed") -> None:
        self.docs, self.status = docs, status

    async def delete_org(self, org_id: str) -> WriteOutcome:
        if self.status == "completed":
            self.docs[org_id] = 0
        return WriteOutcome(completed=self.status == "completed", status=self.status)

    async def count_org(self, org_id: str) -> int:
        return self.docs.get(org_id, 0)


class Vectors:
    def __init__(self) -> None:
        self.points = {"shared": {A: 2, B: 4}}
        self.deleted: list[tuple[str, str]] = []
        self.scrolled: list[str] = []

    async def filter_collection(self, must: dict | None = None, **_: object) -> dict | None:
        return must

    async def delete_points(self, collection_name: str, **kw: dict) -> None:
        org = kw["filter"].get("orgId") or kw["filter"]["metadata.orgId"]
        self.deleted.append((collection_name, org))
        self.points[collection_name][org] = 0

    async def collection_exists(self, name: str) -> bool:
        return name in self.points

    def record_index(self) -> _RecordIndex | None:
        return None

    def record_index_writer(self) -> InMemoryIndexWriter | None:
        return None

    async def scroll(self, name: str, flt: dict, limit: int, **_: object) -> SimpleNamespace:
        self.scrolled.append(name)
        return SimpleNamespace(points=[0] * self.points[name].get(next(iter(flt.values())), 0))


class _Shared:
    """The default mapping: every managed collection of the type, for every org."""

    collections_by_org = CollectionStrategy.collections_by_org


class _OwnPerOrg:
    """A layout with a collection per org (``org_<id>``) next to collections shared by every org."""

    def collections_by_org(self, org_ids: list[str], collection_type: CollectionType, managed: list) -> dict:
        of_type = [m.name for m in managed if m.collection_type == collection_type.value]
        return {o: [n for n in of_type if n == f"org_{o}" or not n.startswith("org_")] for o in org_ids}


def _registry(write_collection: str, managed: list[str], strategy: object | None = None) -> MagicMock:
    registry = MagicMock()
    registry.resolve_write_collection = MagicMock(return_value=write_collection)
    registry.list_managed_collections = AsyncMock(
        return_value=[SimpleNamespace(name=n, collection_type=CollectionType.RECORDS.value) for n in managed]
    )
    registry.delete_collection = AsyncMock()
    registry.strategy = strategy or _Shared()
    return registry


async def test_shared_collections_lose_only_the_orgs_points() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    entities = MagicMock(delete_entities_for_org=AsyncMock())
    await delete_org_vectors(MagicMock(), A, registry, vectors, entities)
    assert vectors.deleted == [("shared", A)] and vectors.points["shared"] == {A: 0, B: 4}
    registry.delete_collection.assert_not_awaited()
    entities.delete_entities_for_org.assert_awaited_once_with(A)
    assert await count_org_vectors(A, registry, vectors, None) == 0
    assert await count_org_vectors(B, registry, vectors, None) == 4


async def test_the_orgs_own_collection_is_dropped_whole() -> None:
    own = f"records_{A}"
    vectors, registry = Vectors(), _registry(own, [own, "shared"])
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    registry.delete_collection.assert_awaited_once_with(own)
    assert vectors.deleted == []


async def test_an_unmanaged_own_collection_falls_back_to_a_filtered_delete() -> None:
    vectors, registry = Vectors(), _registry(f"records_{A}", ["shared"])
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    registry.delete_collection.assert_not_awaited()
    assert vectors.deleted == [("shared", A)]


async def test_a_strategy_that_needs_more_than_the_org_deletes_by_filter() -> None:
    """Per connector type: no collection is named by the org alone, so its points go from every managed collection."""
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    registry.resolve_write_collection = MagicMock(side_effect=IncompleteCollectionContext("connector_name missing"))
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    registry.delete_collection.assert_not_awaited()
    assert vectors.deleted == [("shared", A)] and vectors.points["shared"] == {A: 0, B: 4}


async def test_no_org_is_refused() -> None:
    with pytest.raises(ValueError):
        await delete_org_vectors(MagicMock(), "", _registry("shared", []), Vectors(), None)


async def test_without_an_entity_store_the_orgs_entity_points_go_from_the_shared_collection() -> None:
    """Also a point whose connector is not one of the org's apps, which no connector delete reaches."""
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    vectors.points["entities"] = {A: 1, B: 1}
    assert await count_org_vectors(A, registry, vectors, None) == 3
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert ("entities", A) in vectors.deleted and vectors.points["entities"] == {A: 0, B: 1}
    assert await count_org_vectors(A, registry, vectors, None) == 0
    assert await count_org_vectors(B, registry, vectors, None) == 5


async def test_an_entity_store_deletes_the_entities_itself() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    vectors.points["entities"] = {A: 1}
    entities = MagicMock(delete_entities_for_org=AsyncMock(), existing_collection=AsyncMock(return_value="entities"))
    await delete_org_vectors(MagicMock(), A, registry, vectors, entities)
    entities.delete_entities_for_org.assert_awaited_once_with(A)
    assert ("entities", A) not in vectors.deleted
    assert await count_org_vectors(A, registry, vectors, entities) == 1


async def test_a_filtered_erase_touches_only_the_collections_that_can_hold_the_orgs_points() -> None:
    vectors, registry = Vectors(), _registry("shared", [f"org_{A}", f"org_{B}", "shared"], _OwnPerOrg())
    vectors.points.update({f"org_{A}": {A: 3}, f"org_{B}": {B: 5}})
    registry.resolve_write_collection = MagicMock(side_effect=IncompleteCollectionContext("connector_name missing"))
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert sorted(vectors.deleted) == [(f"org_{A}", A), ("shared", A)]
    assert await count_org_vectors(A, registry, vectors, None) == 0
    assert f"org_{B}" not in vectors.scrolled
    assert vectors.points[f"org_{B}"] == {B: 5}


async def test_the_record_index_loses_the_orgs_documents_and_the_count_sees_them() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    index = _RecordIndex({A: 7, B: 2})
    vectors.record_index = lambda: index  # type: ignore[method-assign]
    assert await count_org_vectors(A, registry, vectors, None) == 2 + 7
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert index.docs == {A: 0, B: 2}
    assert await count_org_vectors(A, registry, vectors, None) == 0
    assert await count_org_vectors(B, registry, vectors, None) == 4 + 2


async def test_dropping_the_orgs_own_collection_still_erases_its_record_index_documents() -> None:
    own = f"records_{A}"
    vectors, registry = Vectors(), _registry(own, [own, "shared"])
    index = _RecordIndex({A: 7, B: 2})
    vectors.record_index = lambda: index  # type: ignore[method-assign]
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    registry.delete_collection.assert_awaited_once_with(own)
    assert index.docs == {A: 0, B: 2}


async def test_a_record_index_delete_still_applying_fails_the_erase() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    index = _RecordIndex({A: 7}, status="wait_timeout")
    vectors.record_index = lambda: index  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="record index"):
        await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert await count_org_vectors(A, registry, vectors, None) == 7


async def test_the_orgs_projected_documents_are_purged_and_another_orgs_stay() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    writer = InMemoryIndexWriter()
    await writer.upsert_attributes_fenced([doc(A, "r1", rev=1), doc(A, "r2", rev=1), doc(B, "r3", rev=1)], insert_scope=stale_marker_scope,
                                          repair=False)
    vectors.record_index_writer = lambda: writer  # type: ignore[method-assign]
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert await writer.read(A, ["r1", "r2"]) == {}
    assert set(await writer.read(B, ["r3"])) == {"r3"}


async def test_projected_documents_left_behind_count_as_a_residue() -> None:
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    vectors.points["shared"] = {A: 0, B: 0}
    writer = InMemoryIndexWriter()
    await writer.upsert_attributes_fenced([doc(A, "r1", rev=1)], insert_scope=stale_marker_scope, repair=False)
    vectors.record_index_writer = lambda: writer  # type: ignore[method-assign]
    assert await count_org_vectors(A, registry, vectors, None) == 1
    assert await count_org_vectors(B, registry, vectors, None) == 0
    await writer.purge(A, None)
    assert await count_org_vectors(A, registry, vectors, None) == 0


async def test_an_opensearch_erase_succeeds_when_the_projector_never_created_its_index() -> None:
    """The projector creates the index only once it runs; org erase reaches the writer whether or not it did."""
    missing = NotFoundError(404, "index_not_found_exception", {})
    client = MagicMock()
    client.indices.refresh = AsyncMock(side_effect=missing)
    client.delete_by_query = AsyncMock(side_effect=missing)
    client.search = AsyncMock(side_effect=missing)
    writer = OpenSearchRecordIndexWriter(lambda: client)
    vectors, registry = Vectors(), _registry("shared", ["shared"])
    vectors.record_index_writer = lambda: writer  # type: ignore[method-assign]
    await delete_org_vectors(MagicMock(), A, registry, vectors, None)
    assert await count_org_vectors(A, registry, vectors, None) == 0
    assert await writer.collect_tombstones(A, "c1", deleted_before_ms=1, limit=10) == 0
    assert await writer.versions(A, "c1", after=None, limit=10) == []
