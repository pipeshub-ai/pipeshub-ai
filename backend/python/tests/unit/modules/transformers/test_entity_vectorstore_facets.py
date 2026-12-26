"""Record and record group points carry the facets that tell work kinds apart
(``recordType``, ``itemType``, ``groupType``), each indexed, written without
re-embedding a point that only lacked them, and searchable as their own
requests."""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.retrieval import degraded_notice
from app.modules.transformers.entity_vectorstore import (
    EntityFacetRequest,
    EntitySearchPass,
    EntityVectorStore,
)
from tests.support.embedding_config import config_service
from tests.support.entity_vector_db import (
    FakeEmbeddingModel,
    FakeEntityVectorDB,
    embedding_models,
    recreate_lock_redis,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "org-1"


class _Counting(FakeEmbeddingModel):
    def __init__(self, value: float, dimension: int) -> None:
        super().__init__(value, dimension)
        self.embedded: list[str] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embedded.extend(texts)
        return super().embed_documents(texts)


MODEL = _Counting(1.0, 4)


@pytest.fixture(autouse=True)
def _models() -> Iterator[None]:
    MODEL.embedded.clear()
    with embedding_models({}), patch("app.utils.llm.get_default_embedding_model", return_value=MODEL), \
            recreate_lock_redis():
        yield


def _store(db: FakeEntityVectorDB) -> EntityVectorStore:
    return EntityVectorStore(
        logger=logging.getLogger("entity-facets-test"), config_service=config_service(), vector_db_service=db,
        recreate_on_dimension_mismatch=True,
    )


def _meta(db: FakeEntityVectorDB, entity_id: str) -> dict:
    return next(p.payload["metadata"] for p in db.entity_points.values() if p.payload["metadata"]["entityId"] == entity_id)


class TestPayload:
    def test_a_record_point_carries_its_record_and_item_type_upper_case(self) -> None:
        payload = EntityRecord.for_record("r1", "Atlas", ORG, "c1", "g1", record_type="ticket", item_type="Epic") \
            .to_vector_payload()
        assert payload["recordType"] == "TICKET"
        assert payload["itemType"] == "EPIC"
        assert "groupType" not in payload

    def test_a_group_point_carries_its_group_type(self) -> None:
        payload = EntityRecord.for_record_group("g1", "KEEL", ORG, "c1", group_type="PROJECT").to_vector_payload()
        assert payload["groupType"] == "PROJECT"
        assert "recordType" not in payload

    def test_other_points_keep_the_payload_they_had(self) -> None:
        topic = EntityRecord(
            entity_id="t1", entity_type=EntityType.TOPIC, name="Pricing", org_id=ORG,
            type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
        )
        assert not {"recordType", "itemType", "groupType"} & set(topic.to_vector_payload())
        assert "recordType" not in EntityRecord.for_record("r1", "x", ORG, "c1", None).to_vector_payload()


class TestIndexes:
    async def test_each_facet_has_a_keyword_index(self) -> None:
        db = FakeEntityVectorDB()
        created: list[tuple[str, dict]] = []

        async def create_index(collection_name: str, field_name: str, field_schema: dict) -> None:
            created.append((field_name, field_schema))

        db.create_index = create_index  # type: ignore[method-assign]
        await _store(db).ensure_collection()
        for facet in ("recordType", "itemType", "groupType"):
            assert any(f == f"metadata.{facet}" and schema["type"] == "keyword" for f, schema in created)


class TestPayloadOnlyWrites:
    async def test_a_point_written_before_facets_gets_them_without_being_embedded_again(self) -> None:
        db = FakeEntityVectorDB()
        store = _store(db)
        await store.upsert_entities_batch([EntityRecord.for_record("r1", "Atlas", ORG, "c1", "g1")],
                                          merge_membership=False)
        assert MODEL.embedded == ["Atlas"]
        vector = list(db.entity_points[next(iter(db.entity_points))].dense_vector)

        outcome = await store.upsert_entities_batch(
            [EntityRecord.for_record("r1", "Atlas", ORG, "c1", "g1", record_type="PROJECT")], merge_membership=False,
        )

        assert MODEL.embedded == ["Atlas"]
        assert outcome.membership_only == 1 and outcome.written == 0
        assert _meta(db, "r1")["recordType"] == "PROJECT"
        assert db.entity_points[next(iter(db.entity_points))].dense_vector == vector

    async def test_a_renamed_record_is_embedded_again(self) -> None:
        db = FakeEntityVectorDB()
        store = _store(db)
        await store.upsert_entities_batch([EntityRecord.for_record("r1", "Atlas", ORG, "c1", None)],
                                          merge_membership=False)
        await store.upsert_entities_batch(
            [EntityRecord.for_record("r1", "Atlas v2", ORG, "c1", None, record_type="PROJECT")], merge_membership=False,
        )
        assert MODEL.embedded == ["Atlas", "Atlas v2"]

    async def test_a_facet_the_record_lost_is_rewritten_not_left_behind(self) -> None:
        db = FakeEntityVectorDB()
        store = _store(db)
        await store.upsert_entities_batch(
            [EntityRecord.for_record("r1", "Atlas", ORG, "c1", None, record_type="TICKET", item_type="EPIC")],
            merge_membership=False,
        )
        await store.upsert_entities_batch(
            [EntityRecord.for_record("r1", "Atlas", ORG, "c1", None, record_type="TICKET")], merge_membership=False,
        )
        assert "itemType" not in _meta(db, "r1")

    async def test_the_backfill_writes_facets_onto_existing_points_only(self) -> None:
        db = FakeEntityVectorDB()
        store = _store(db)
        await store.upsert_entities_batch(
            [EntityRecord.for_record(r, r, ORG, "c1", None) for r in ("r1", "r2", "r3")], merge_membership=False,
        )
        embedded = list(MODEL.embedded)

        writes = await store.update_entity_facets(ORG, "record", {
            "r1": {"recordType": "PROJECT"}, "r2": {"recordType": "PROJECT"},
            "r3": {"recordType": "TICKET", "itemType": "EPIC"}, "gone": {"recordType": "PROJECT"},
        })

        assert writes == 2  # one write per distinct set of facets
        assert MODEL.embedded == embedded
        assert _meta(db, "r1")["recordType"] == _meta(db, "r2")["recordType"] == "PROJECT"
        assert (_meta(db, "r3")["recordType"], _meta(db, "r3")["itemType"]) == ("TICKET", "EPIC")
        assert {p.payload["metadata"]["entityId"] for p in db.entity_points.values()} == {"r1", "r2", "r3"}
        assert _meta(db, "r1")["name"] == "r1" and _meta(db, "r1")["orgId"] == ORG

    async def test_the_backfill_reaches_points_a_collection_reset_stored_under_its_own_ids(self) -> None:
        # main's epoch fencing (#5767): after a reset, every point is stored under an id made for the reset's token.
        from app.services.vector_db.collection_epoch import RESET_TOKEN_PREFIX, Fence

        db = FakeEntityVectorDB()
        store = _store(db)
        guard = store._guard()
        real_capture = guard.capture

        async def reset_fence(collection: str) -> Fence:
            await real_capture(collection)
            return Fence(collection, f"{RESET_TOKEN_PREFIX}-after-a-model-change")

        guard.capture = reset_fence  # type: ignore[method-assign]
        await store.upsert_entities_batch(
            [EntityRecord.for_record(r, r, ORG, "c1", None) for r in ("r1", "r2")], merge_membership=False,
        )
        for point in db.entity_points.values():
            point.payload["metadata"].pop("recordType", None)

        await store.update_entity_facets(ORG, "record", {"r1": {"recordType": "PROJECT"}, "r2": {"recordType": "PROJECT"}})

        assert {_meta(db, r).get("recordType") for r in ("r1", "r2")} == {"PROJECT"}

    async def test_the_backfill_of_an_org_without_a_collection_writes_nothing(self) -> None:
        assert await _store(FakeEntityVectorDB()).update_entity_facets(ORG, "record", {"r1": {"recordType": "X"}}) == 0


class TestFacetRequests:
    async def _seeded(self) -> tuple[FakeEntityVectorDB, EntityVectorStore]:
        db = FakeEntityVectorDB()
        store = _store(db)
        await store.upsert_entities_batch([
            EntityRecord.for_record("p1", "Atlas", ORG, "wiki", None, record_type="WEBPAGE"),
            EntityRecord.for_record("t1", "Atlas launch checklist", ORG, "wiki", None, record_type="TICKET"),
            EntityRecord.for_record("e1", "Atlas incident", ORG, "desk", "kb-desk", record_type="TICKET", item_type="INCIDENT"),
        ], merge_membership=False)
        await store.upsert_entities_batch([
            EntityRecord.for_record_group("kb-desk", "Atlas", ORG, "desk", group_type="KB"),
            EntityRecord.for_record_group("kb-wiki", "Atlas wiki KB", ORG, "wiki", group_type="KB"),
        ], merge_membership=False)
        return db, store

    async def test_only_the_facet_requests_run_when_no_type_is_asked_for(self) -> None:
        db, store = await self._seeded()
        (hits,) = await store.search_entities_passes(
            "Atlas", ORG, [EntitySearchPass(org_wide=True)],
            facet_requests=[
                EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),)),
                EntityFacetRequest("record", (("itemType", ("INCIDENT", "PROBLEM")),)),
                EntityFacetRequest("record_group", (("groupType", ("KB",)),), frozenset({"desk"})),
            ],
        )
        assert sorted(h["entityId"] for h in hits) == ["e1", "kb-desk", "p1"]
        musts = [r.filter["must"] for r in db.searches[-3:]]
        assert musts[0]["metadata.recordType"] == ["WEBPAGE"] and musts[0]["metadata.entityType"] == "record"
        assert musts[1]["metadata.itemType"] == ["INCIDENT", "PROBLEM"]
        assert musts[2]["metadata.groupType"] == ["KB"] and musts[2]["connectorIds"] == ["desk"]
        assert next(h for h in hits if h["entityId"] == "p1")["recordType"] == "WEBPAGE"

    async def test_a_request_without_facets_is_every_point_of_its_type(self) -> None:
        _, store = await self._seeded()
        (hits,) = await store.search_entities_passes(
            "Atlas", ORG, [EntitySearchPass(org_wide=True)], facet_requests=[EntityFacetRequest("record")],
        )
        assert sorted(h["entityId"] for h in hits) == ["e1", "p1", "t1"]

    async def test_a_facet_request_that_returned_its_limit_is_reported_full(self) -> None:
        """Two requests of a top 4 ask for 2 each: the unfiltered one has 3 points and fills its 2, the page one
        has 1. Only a full request may have left a point of its filter unreturned."""
        _, store = await self._seeded()
        (hits,) = await store.search_entities_passes(
            "Atlas", ORG, [EntitySearchPass(org_wide=True)], top_k=4,
            facet_requests=[EntityFacetRequest("record"), EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),))],
        )
        assert hits.full_facet_requests == frozenset({0})

    async def test_a_facet_request_the_store_cut_short_is_reported_full(self) -> None:
        """A request the store answered from part of its search (its time limit) may have left any point of its filter
        unreturned, though it came back short of its limit: it counts as full, so a pending app's notice stays."""
        db, store = await self._seeded()
        answer = db.query_nearest_points

        async def cut_first(collection_name: str, requests: list) -> list:
            batch = await answer(collection_name, requests)
            batch[0] = [replace(hit, degraded="timeout") for hit in batch[0][:1]]
            return batch

        with patch.object(db, "query_nearest_points", cut_first):
            (hits,) = await store.search_entities_passes(
                "Atlas", ORG, [EntitySearchPass(org_wide=True)], top_k=4,
                facet_requests=[EntityFacetRequest("record"), EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),))],
            )
        assert hits.full_facet_requests == frozenset({0})

    async def test_a_cut_that_left_a_request_no_hits_to_flag_counts_every_request_as_full(self) -> None:
        """A store notes a cut with no hits to mark for the call, not for one request: every facet request may then
        have been the one cut."""
        db, store = await self._seeded()

        async def cut_to_nothing(collection_name: str, requests: list) -> list:
            degraded_notice.note("timeout")
            return [[] for _ in requests]

        with patch.object(db, "query_nearest_points", cut_to_nothing):
            (hits,) = await store.search_entities_passes(
                "Atlas", ORG, [EntitySearchPass(org_wide=True)], top_k=4,
                facet_requests=[EntityFacetRequest("record"), EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),))],
            )
        assert list(hits) == [] and hits.full_facet_requests == frozenset({0, 1})

    async def test_a_pass_with_no_request_reports_nothing_full(self) -> None:
        _, store = await self._seeded()
        (hits,) = await store.search_entities_passes(
            "Atlas", ORG, [EntitySearchPass()], facet_requests=[EntityFacetRequest("record")], top_k=1,
        )
        assert list(hits) == [] and hits.full_facet_requests == frozenset()

    async def test_facet_requests_add_to_the_asked_types(self) -> None:
        _, store = await self._seeded()
        (hits,) = await store.search_entities_passes(
            "Atlas", ORG, [EntitySearchPass(org_wide=True)], entity_types=["record_group"],
            facet_requests=[EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),))],
        )
        assert sorted(h["entityId"] for h in hits) == ["kb-desk", "kb-wiki", "p1"]
