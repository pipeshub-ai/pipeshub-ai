"""A provider whose embedding model and dimension belong to each org's space (pgvector) cannot answer a collection-wide
question: a scroll or a read by id names an org, and the collection is never dropped for one org's model. The store then
initialises without probing a stored point, and every read by id runs for the org it is about."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.core import org_context
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.transformers import entity_vectorstore as module
from app.modules.transformers.entity_vectorstore import EntityVectorStore
from app.services.vector_db.errors import OrgRequired, SpaceMismatch
from app.services.vector_db.models import (
    ScrollResult,
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorPoint,
)
from tests.support.embedding_config import (
    config_service,
    embedding_config,
    switch_embedding_model,
)
from tests.support.entity_vector_db import (
    FakeEmbeddingModel,
    FakeEntityVectorDB,
    embedding_models,
    recreate_lock_redis,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.services.vector_db.filter_expression import FilterExpression

ORG_A, ORG_B = "a" * 24, "b" * 24


@pytest.fixture(autouse=True)
def _env() -> Iterator[None]:
    with embedding_models({}), patch("app.utils.llm.get_default_embedding_model", return_value=FakeEmbeddingModel(1.0, 4)), recreate_lock_redis():
        yield


class _OrgSpaceDB(FakeEntityVectorDB):
    """What pgvector demands: every scroll pins an org, a read by id has the request's."""

    def __init__(self, dimension: int = 4) -> None:
        super().__init__(dimension)
        self.catalog: dict[str, str] = {}
        self.scrolls = 0

    def get_capabilities(self) -> VectorDBCapabilities:
        return VectorDBCapabilities(stamps_in_catalog=True, spaces_per_org=True)

    async def get_collection_stamp(self, name: str) -> str | None:
        return self.catalog.get(name)

    async def set_collection_stamp(self, name: str, stamp: str) -> str:
        return self.catalog.setdefault(name, stamp)

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: str | None = None,
        with_payload: list[str] | None = None,
    ) -> ScrollResult:
        self.scrolls += 1
        if not scroll_filter["must"].get("metadata.orgId"):
            raise OrgRequired("a scroll needs the organisation")
        return await super().scroll(collection_name, scroll_filter, limit, offset, with_payload)

    async def retrieve_points(self, collection_name: str, ids: list[str]) -> list[VectorPoint]:
        org_context.current()          # MissingOrgContext when no org is bound
        return await super().retrieve_points(collection_name, ids)


def _store(db) -> EntityVectorStore:
    return EntityVectorStore(
        logger=logging.getLogger("org-space-test"), config_service=config_service(), vector_db_service=db,
        recreate_on_dimension_mismatch=True,
    )


def _entity(org: str, entity_id: str) -> EntityRecord:
    return EntityRecord(
        entity_id=entity_id, entity_type=EntityType.TOPIC, name=f"Name {entity_id}", org_id=org,
        type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE, connector_ids=["c1"], record_group_ids=["g1"],
    )


async def test_initialising_reads_no_point_and_the_rebuild_leader_gets_its_fingerprint() -> None:
    db = _OrgSpaceDB()
    store = _store(db)
    assert (await store.embedding_fingerprint(recreate=True)).endswith(":4")
    assert await store.collection_stamp()
    assert db.scrolls == 0


async def test_another_dimension_in_one_orgs_space_never_drops_the_collection() -> None:
    db = _OrgSpaceDB(dimension=6)          # what one org's space reports through get_collection_info
    db.points["x"] = module.VectorPoint(id="x", payload={"metadata": {"entityId": "e", "entityType": "topic"}})
    store = _store(db)
    await store.embedding_fingerprint(recreate=True)
    assert db.deletions == 0 and "x" in db.points


async def test_a_batch_of_two_orgs_is_written_org_by_org_without_a_bound_org() -> None:
    db = _OrgSpaceDB()
    store = _store(db)
    outcome = await store.upsert_entities_batch([_entity(ORG_A, "t1"), _entity(ORG_B, "t2")])
    assert outcome.failed == 0 and len(db.entity_points) == 2
    again = await store.upsert_entities_batch([_entity(ORG_A, "t1"), _entity(ORG_B, "t2")])
    assert again.failed == 0


async def test_an_org_other_than_the_bound_one_is_refused() -> None:
    db = _OrgSpaceDB()
    store = _store(db)
    with org_context.for_org(ORG_A, job="test"):
        outcome = await store.upsert_entities_batch([_entity(ORG_B, "t2")])
    assert outcome.failed == 1 and not db.entity_points


async def test_two_orgs_sharing_a_collection_are_never_written_in_one_batch() -> None:
    """A provider with a space per org takes one org per write; grouping a batch by collection alone would mix them."""
    db = _OrgSpaceDB()
    batches: list[set[str]] = []
    real = db.upsert_points

    async def spy(collection_name: str, points: list[VectorPoint], *a: object, **k: object) -> None:
        batches.append({p.payload["metadata"]["orgId"] for p in points if "orgId" in p.payload.get("metadata", {})})
        await real(collection_name, points, *a, **k)

    db.upsert_points = spy
    store = _store(db)
    assert store._collection_name_for(ORG_A) == store._collection_name_for(ORG_B)    # one shared collection

    await store.upsert_entities_batch([_entity(ORG_A, "t1"), _entity(ORG_B, "t2"), _entity(ORG_A, "t3")])

    written = [b for b in batches if b]
    assert written and all(len(b) == 1 for b in written)
    assert set().union(*written) == {ORG_A, ORG_B}


async def test_an_empty_id_list_deletes_nothing_and_never_widens_to_the_org() -> None:
    """An empty list is "match nothing" on every provider; the store must not turn it into an org-wide delete."""
    db = _OrgSpaceDB()
    store = _store(db)
    await store.upsert_entities_batch([_entity(ORG_A, "t1")])
    before = dict(db.entity_points)

    await store.delete_entities(ORG_A, "topic", [])
    await store.delete_entities(ORG_A, "topic", ["", None])

    assert db.entity_points == before


class _PinnedSpaceDB(_OrgSpaceDB):
    """One org's space as pgvector keeps it: tied to the model and dimension of the first write, replaced by a write of another
    only while the org holds no point (of any collection), and a query of another dimension is refused."""

    def __init__(self, model: str, dimension: int, record_points: int = 0) -> None:
        super().__init__(dimension)
        self.space = (model, dimension)
        self.record_points = record_points

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        return VectorCollectionInfo(name=collection_name, exists=True, dense_dimension=self.space[1], points_count=len(self.points))

    async def org_holds_points(self, except_collection: str | None = None) -> bool:
        org_context.current_org_id()
        return self.record_points > 0 or (except_collection != "entities" and bool(self.entity_points))

    async def org_space_accepts(self, identity: str | None, dimension: int, current_identity: str | None = None) -> bool:
        return self.space == (identity, dimension)

    async def upsert_points(self, collection_name: str, points: list[VectorPoint], *a: object, **k: object) -> None:
        models = {p.payload["metadata"].get("embeddingModel") for p in points if p.payload["metadata"].get("entityId")}
        for model in models:
            wanted = (model, len(points[0].dense_vector or []))
            if wanted != self.space:
                if self.record_points or self.entity_points:
                    raise SpaceMismatch(f"the organisation's embedding space is {self.space}, not {wanted}")
                self.space, self.dimension = wanted, wanted[1]
        await super().upsert_points(collection_name, points)

    async def delete_points(self, collection_name: str, filter: dict, refresh: bool = False) -> None:  # noqa: A002
        for point in self._matching(filter):
            del self.points[point.id]

    async def query_nearest_points(self, collection_name: str, requests: list) -> list:
        for request in requests:
            if len(request.dense_query or []) != self.space[1]:
                raise SpaceMismatch(f"the query has {len(request.dense_query or [])} dimensions; the organisation's embedding space has {self.space[1]}")
        return await super().query_nearest_points(collection_name, requests)


def _pinned_by_old_entities(db: _PinnedSpaceDB) -> None:
    for i in range(4):          # what the entity index embedded at the org's creation, with the built-in model
        db.points[f"old{i}"] = VectorPoint(id=f"old{i}", dense_vector=[1.0] * 6, payload={"metadata": {
            "orgId": ORG_A, "entityId": f"old{i}", "entityType": "topic", "embeddingModel": "default:built-in:6"}})


async def test_entity_points_alone_no_longer_pin_the_orgs_space_after_a_model_change() -> None:
    """The space was pinned (6 dims) by entity points only; the model now in use has 4. The rebuild leader drops those points,
    its next write re-pins the space at 4 dims, and a search at the new size works."""
    db = _PinnedSpaceDB("default:built-in:6", 6)
    _pinned_by_old_entities(db)
    store = _store(db)

    await store.recreate_stale_collection(ORG_A)          # what the rebuild does for the org before it projects it

    assert not db.entity_points
    outcome = await store.upsert_entities_batch([_entity(ORG_A, "t1")])
    assert outcome.failed == 0 and db.space == (await store.embedding_fingerprint(), 4)
    hits = await store.search_entities("Name t1", ORG_A, {"g1"}, {"c1"}, score_threshold=0.0)
    assert [h["entityId"] for h in hits] == ["t1"]
    await store.recreate_stale_collection(ORG_A)          # the space takes the model now: nothing more is dropped
    assert set(db.entity_points) == {store._point_id(ORG_A, "topic", "t1")}


async def test_indexed_content_keeps_the_space_and_its_entity_points() -> None:
    """Record points tie the space to the old model for real: the entity points are not dropped (the guard refuses the change)."""
    db = _PinnedSpaceDB("default:built-in:6", 6, record_points=3)
    _pinned_by_old_entities(db)
    store = _store(db)

    await store.recreate_stale_collection(ORG_A)

    assert len(db.entity_points) == 4 and db.space == ("default:built-in:6", 6)


async def test_a_store_that_never_drops_leaves_the_space_alone() -> None:
    db = _PinnedSpaceDB("default:built-in:6", 6)
    _pinned_by_old_entities(db)
    store = EntityVectorStore(logger=logging.getLogger("org-space-test"), config_service=config_service(), vector_db_service=db)
    await store.recreate_stale_collection(ORG_A)
    assert len(db.entity_points) == 4


async def test_a_process_on_a_stale_cached_model_never_drops_entity_points_of_the_newer_one() -> None:
    """Another process saved a newer model and its entity points already re-pinned the space; this process missed the change
    notification and still holds the old model in its cache. It must not read those fresh points as stale and drop them."""
    db = _PinnedSpaceDB("openai:old:6", 6)
    store = EntityVectorStore(
        logger=logging.getLogger("org-space-test"), config_service=config_service(embedding_config("openai", "old")),
        vector_db_service=db, recreate_on_dimension_mismatch=True,
    )
    with embedding_models({"old": FakeEmbeddingModel(1.0, 4)}):
        assert await store.embedding_fingerprint(recreate=True) == "openai:old:4"      # this process: the old model, cached
    await switch_embedding_model(store.config_service, embedding_config("openai", "newer"), notify=False)
    db.points.clear()
    db.space = ("openai:newer:6", 6)
    for i in range(2):
        db.points[f"new{i}"] = VectorPoint(id=f"new{i}", dense_vector=[1.0] * 6, payload={"metadata": {
            "orgId": ORG_A, "entityId": f"new{i}", "entityType": "topic", "embeddingModel": "openai:newer:6"}})

    await store.recreate_stale_collection(ORG_A)

    assert set(db.entity_points) == {"new0", "new1"} and db.space == ("openai:newer:6", 6)
    with embedding_models({"newer": FakeEmbeddingModel(1.0, 6)}):
        await store.recreate_stale_collection(ORG_A)                    # the next call reads the newer model: the space takes it
        assert await store.embedding_fingerprint() == "openai:newer:6"
    assert set(db.entity_points) == {"new0", "new1"}
