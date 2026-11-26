"""An erased org's vectors: its own collection is dropped whole, shared collections lose only its points, and the count
sees what is left."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors

pytestmark = pytest.mark.asyncio

A, B = "507f1f77bcf86cd799439011", "507f1f77bcf86cd799439012"


class Vectors:
    def __init__(self) -> None:
        self.points = {"shared": {A: 2, B: 4}}
        self.deleted: list[tuple[str, str]] = []

    async def filter_collection(self, must: dict | None = None, **_: object) -> dict | None:
        return must

    async def delete_points(self, collection_name: str, **kw: dict) -> None:
        org = kw["filter"]["orgId"]
        self.deleted.append((collection_name, org))
        self.points[collection_name][org] = 0

    async def collection_exists(self, name: str) -> bool:
        return name in self.points

    async def scroll(self, name: str, flt: dict, limit: int, **_: object) -> SimpleNamespace:
        return SimpleNamespace(points=[0] * self.points[name].get(next(iter(flt.values())), 0))


def _registry(write_collection: str, managed: list[str]) -> MagicMock:
    registry = MagicMock()
    registry.resolve_write_collection = MagicMock(return_value=write_collection)
    registry.list_managed_collections = AsyncMock(return_value=[SimpleNamespace(name=n) for n in managed])
    registry.delete_collection = AsyncMock()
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


async def test_no_org_is_refused() -> None:
    with pytest.raises(ValueError):
        await delete_org_vectors(MagicMock(), "", _registry("shared", []), Vectors(), None)
