"""What the entity index rebuild needs from EntityVectorStore: a forced
rewrite, a count of what was not written, a raising delete, paging of an
org's points, the embedding fingerprint, and recreating the collection when
the model's dimension changed."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.transformers.entity_vectorstore import (
    EMBEDDING_MODEL_FIELD,
    EntityPointRef,
    EntityVectorStore,
)
from app.services.vector_db.models import (
    ScrollResult,
    VectorCollectionInfo,
    VectorPoint,
)
from tests.support.embedding_config import config_service as embedding_config_service
from tests.support.embedding_config import skip_bootstrap
from tests.support.entity_vector_db import recreate_lock_redis

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "org-1"


@pytest.fixture(autouse=True)
def _recreate_lock() -> Iterator[None]:
    with recreate_lock_redis():
        yield


class _StatefulVectorDB:
    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.upserts: list[list[VectorPoint]] = []
        self.fail_upserts = False
        self.fail_reads = False

    def get_capabilities(self) -> MagicMock:
        return MagicMock(supports_sparse_vectors=False)

    async def retrieve_points(self, collection: str, ids: list[str]) -> list[VectorPoint]:
        if self.fail_reads:
            raise RuntimeError("vector db down")
        return [VectorPoint(id=i, payload=dict(self.points[i])) for i in ids if i in self.points]

    async def upsert_points(self, collection_name: str, points: list[VectorPoint]) -> None:
        if self.fail_upserts:
            raise RuntimeError("write failed")
        self.upserts.append(list(points))
        for point in points:
            self.points[point.id] = dict(point.payload)

    async def update_payload_by_ids(self, collection: str, ids: list[str], payload: dict, *, org_id) -> None:
        for point_id in ids:
            self.points[point_id].update(payload)


def _store(db: _StatefulVectorDB | MagicMock, **kwargs: bool) -> tuple[EntityVectorStore, MagicMock]:
    store = EntityVectorStore(
        logger=logging.getLogger("entity-store-test"),
        config_service=embedding_config_service(),
        vector_db_service=db,
        **kwargs,
    )
    skip_bootstrap(store)
    store._model_id, store._embedding_size = "openAI:text-embedding-3-small", 2
    embed = MagicMock(side_effect=lambda texts: [[0.1, 0.2] for _ in texts])
    store._dense_embeddings = MagicMock(embed_documents=embed)
    store._sparse_embedder = None
    return store, embed


def _topic(entity_id: str = "t1", name: str = "Pricing") -> EntityRecord:
    return EntityRecord(
        entity_id=entity_id, entity_type=EntityType.TOPIC, name=name, org_id=ORG,
        connector_ids=["c1"], type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
    )


class TestEmbeddingModelOnPoints:
    """Each point records the model that embedded it; a point from another
    model, or from before this was recorded, is re-embedded on its next write."""

    async def test_point_records_the_model(self) -> None:
        db = _StatefulVectorDB()
        store, _ = _store(db)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        (payload,) = db.points.values()
        assert payload["metadata"][EMBEDDING_MODEL_FIELD] == store._fingerprint()

    async def test_same_model_unchanged_point_is_skipped(self) -> None:
        db = _StatefulVectorDB()
        store, embed = _store(db)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert embed.call_count == 1

    async def test_point_from_another_model_is_reembedded(self) -> None:
        db = _StatefulVectorDB()
        store, embed = _store(db)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        store._model_id = "openAI:text-embedding-3-large"
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert embed.call_count == 2
        (payload,) = db.points.values()
        assert payload["metadata"][EMBEDDING_MODEL_FIELD] == store._fingerprint()

    async def test_point_without_a_recorded_model_is_reembedded(self) -> None:
        db = _StatefulVectorDB()
        store, embed = _store(db)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        (payload,) = db.points.values()
        del payload["metadata"][EMBEDDING_MODEL_FIELD]
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert embed.call_count == 2

    async def test_membership_only_change_keeps_the_recorded_model(self) -> None:
        db = _StatefulVectorDB()
        store, embed = _store(db)
        await store.upsert_entities_batch([_topic()])
        await store.upsert_entities_batch([_topic().model_copy(update={"connector_ids": ["c2"]})])
        assert embed.call_count == 1
        (payload,) = db.points.values()
        assert payload["connectorIds"] == ["c1", "c2"]
        assert payload["metadata"][EMBEDDING_MODEL_FIELD] == store._fingerprint()


class TestFailureCount:
    async def test_clean_write_reports_no_failures(self) -> None:
        store, _ = _store(_StatefulVectorDB())
        assert (await store.upsert_entities_batch([_topic("t1"), _topic("t2")])).failed == 0

    async def test_failed_write_counts_every_entity_in_the_batch(self) -> None:
        db = _StatefulVectorDB()
        db.fail_upserts = True
        store, _ = _store(db)
        entities = [_topic(f"t{i}") for i in range(5)]
        assert (await store.upsert_entities_batch(entities, batch_size=2)).failed == 5

    async def test_skipped_merge_on_unknown_membership_counts_as_failed(self) -> None:
        db = _StatefulVectorDB()
        db.fail_reads = True
        store, _ = _store(db)
        assert (await store.upsert_entities_batch([_topic()])).failed == 1

    async def test_empty_name_is_skipped_not_failed(self) -> None:
        store, _ = _store(_StatefulVectorDB())
        outcome = await store.upsert_entities_batch([_topic(name="  ")])
        assert (outcome.failed, outcome.skipped) == (0, 1)


def _mock_db() -> MagicMock:
    db = MagicMock()
    db.get_capabilities.return_value = MagicMock(supports_sparse_vectors=False)
    db.collection_exists = AsyncMock(return_value=True)
    db.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
    db.delete_points = AsyncMock()
    return db


class TestDeleteEntities:
    async def test_deletes_by_org_type_and_ids(self) -> None:
        db = _mock_db()
        store, _ = _store(db)
        await store.delete_entities(ORG, "topic", ["t1", "t2"])
        expr = db.delete_points.await_args.args[1]
        assert expr == {"must": {
            "metadata.orgId": ORG, "metadata.entityType": "topic", "metadata.entityId": ["t1", "t2"],
        }}

    @pytest.mark.parametrize(
        ("org", "ids"), [(ORG, []), ("", ["t1"]), (ORG, ["", None])],
        ids=["no-ids", "no-org", "blank-ids"],
    )
    async def test_never_widens_to_an_empty_filter(self, org: str, ids: list) -> None:
        """Providers drop empty filter values, which would widen the delete."""
        db = _mock_db()
        store, _ = _store(db)
        await store.delete_entities(org, "topic", ids)
        db.delete_points.assert_not_awaited()

    async def test_failure_raises(self) -> None:
        db = _mock_db()
        db.delete_points = AsyncMock(side_effect=RuntimeError("down"))
        store, _ = _store(db)
        with pytest.raises(RuntimeError):
            await store.delete_entities(ORG, "topic", ["t1"])

    async def test_missing_collection_is_a_noop(self) -> None:
        db = _mock_db()
        db.collection_exists = AsyncMock(return_value=False)
        store, _ = _store(db)
        await store.delete_entities(ORG, "topic", ["t1"])
        db.delete_points.assert_not_awaited()


class TestPageEntityPoints:
    async def test_pages_an_orgs_points_of_the_given_types(self) -> None:
        db = _mock_db()
        db.scroll = AsyncMock(return_value=ScrollResult(
            points=[
                VectorPoint(id="p1", payload={"metadata": {"entityType": "topic", "entityId": "t1"}}),
                VectorPoint(id="p2", payload={"metadata": {
                    "entityType": "subcategory", "entityId": "s1", "level": 2,
                }}),
                VectorPoint(id="p3", payload={"metadata": {"entityType": "topic"}}),
            ],
            next_offset="p4",
        ))
        store, _ = _store(db)
        refs, offset = await store.page_entity_points(
            ORG, ["topic", "subcategory"], offset="p1", limit=3,
        )
        assert refs == [
            EntityPointRef("topic", "t1", None),
            EntityPointRef("subcategory", "s1", "2"),
        ]
        assert offset == "p4"
        kwargs = db.scroll.await_args.kwargs
        assert kwargs["scroll_filter"] == {"must": {
            "metadata.orgId": ORG, "metadata.entityType": ["topic", "subcategory"],
        }}
        assert kwargs["offset"] == "p1" and kwargs["limit"] == 3
        assert "page_content" not in kwargs["with_payload"]

    async def test_missing_collection_has_no_points(self) -> None:
        db = _mock_db()
        db.collection_exists = AsyncMock(return_value=False)
        db.scroll = AsyncMock()
        store, _ = _store(db)
        assert await store.page_entity_points(ORG, ["topic"]) == ([], None)
        db.scroll.assert_not_awaited()

    async def test_requires_an_org(self) -> None:
        store, _ = _store(_mock_db())
        with pytest.raises(ValueError):
            await store.page_entity_points("", ["topic"])


# ---------------------------------------------------------------------------
# Initialisation: fingerprint and dimension change
# ---------------------------------------------------------------------------


def _init_store(
    existing_dim: int | None, model_dim: int, *, recreate: bool,
    embedding_config: dict | None = None,
) -> tuple[EntityVectorStore, MagicMock, MagicMock]:
    db = MagicMock()
    db.get_capabilities.return_value = MagicMock(supports_sparse_vectors=False)
    db.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
        name="entities", exists=existing_dim is not None, dense_dimension=existing_dim,
    ))
    db.create_collection = AsyncMock()
    db.delete_collection = AsyncMock()
    db.create_index = AsyncMock()
    db.existing_payload_indexes = AsyncMock(return_value=frozenset())  # none yet: every index is created
    db.filter_collection = AsyncMock(return_value={})
    db.scroll = AsyncMock(return_value=ScrollResult(points=[]))
    config = embedding_config_service(*([embedding_config] if embedding_config else []))
    store = EntityVectorStore(
        logger=logging.getLogger("entity-store-test"), config_service=config,
        vector_db_service=db, recreate_on_dimension_mismatch=recreate,
    )
    model = MagicMock(embed_query=MagicMock(return_value=[0.0] * model_dim))
    return store, db, model


OPENAI = {"provider": "openAI", "isDefault": True, "configuration": {"model": "text-embedding-3-small, other"}}


class TestDimensionChange:
    async def test_mismatch_raises_by_default(self) -> None:
        store, db, model = _init_store(768, 1536, recreate=False, embedding_config=OPENAI)
        with patch("app.utils.llm.get_embedding_model", return_value=model), \
             pytest.raises(VectorStoreError):
            await store._ensure_initialized()
        db.delete_collection.assert_not_awaited()

    async def test_mismatch_without_the_leader_request_raises_when_it_holds_entities(self) -> None:
        store, db, model = _init_store(768, 1536, recreate=True, embedding_config=OPENAI)
        db.scroll = AsyncMock(return_value=ScrollResult(points=[VectorPoint(id="p1", payload={})]))
        with patch("app.utils.llm.get_embedding_model", return_value=model), \
             pytest.raises(VectorStoreError, match="dimension 768"):
            await store._ensure_initialized()
        db.delete_collection.assert_not_awaited()

    async def test_an_indexing_store_recreates_a_mismatch_holding_no_entities(self) -> None:
        store, db, model = _init_store(768, 1536, recreate=True, embedding_config=OPENAI)
        with patch("app.utils.llm.get_embedding_model", return_value=model):
            await store._ensure_initialized()
        db.delete_collection.assert_awaited_once()
        assert db.create_collection.await_args.kwargs["config"].embedding_size == 1536

    async def test_a_collection_another_replica_recreated_meanwhile_is_kept(self) -> None:
        store, db, model = _init_store(768, 1536, recreate=True, embedding_config=OPENAI)
        db.get_collection_info.side_effect = [
            VectorCollectionInfo(name="entities", exists=True, dense_dimension=768),
            VectorCollectionInfo(name="entities", exists=True, dense_dimension=1536),
        ]
        with patch("app.utils.llm.get_embedding_model", return_value=model):
            await store._ensure_initialized(recreate=True)
        db.delete_collection.assert_not_awaited()
        db.create_collection.assert_not_awaited()

    async def test_a_collection_another_replica_created_first_is_used(self) -> None:
        store, db, model = _init_store(None, 1536, recreate=True, embedding_config=OPENAI)
        db.create_collection.side_effect = RuntimeError("Collection `entities` already exists!")
        db.get_collection_info.side_effect = [
            VectorCollectionInfo(name="entities", exists=False),
            VectorCollectionInfo(name="entities", exists=True, dense_dimension=1536),
        ]
        with patch("app.utils.llm.get_embedding_model", return_value=model):
            await store._ensure_initialized()
        assert store._initialized
        db.create_index.assert_awaited()

    async def test_a_failed_create_with_no_usable_collection_raises(self) -> None:
        store, db, model = _init_store(None, 1536, recreate=True, embedding_config=OPENAI)
        db.create_collection.side_effect = RuntimeError("vector db down")
        with patch("app.utils.llm.get_embedding_model", return_value=model), \
             pytest.raises(RuntimeError, match="vector db down"):
            await store._ensure_initialized()
        assert not store._initialized

    async def test_mismatch_recreates_when_enabled(self, caplog) -> None:
        store, db, model = _init_store(768, 1536, recreate=True, embedding_config=OPENAI)
        with patch("app.utils.llm.get_embedding_model", return_value=model), \
             caplog.at_level(logging.WARNING, logger="entity-store-test"):
            await store._ensure_initialized(recreate=True)
        db.delete_collection.assert_awaited_once()
        assert db.create_collection.await_args.kwargs["config"].embedding_size == 1536
        assert any("768" in r.getMessage() and "1536" in r.getMessage() for r in caplog.records)

    async def test_matching_dimension_is_left_alone(self) -> None:
        store, db, model = _init_store(1536, 1536, recreate=True, embedding_config=OPENAI)
        with patch("app.utils.llm.get_embedding_model", return_value=model):
            await store._ensure_initialized()
        db.delete_collection.assert_not_awaited()
        db.create_collection.assert_not_awaited()


class TestFingerprint:
    async def test_configured_model_fingerprint(self) -> None:
        store, _, model = _init_store(1536, 1536, recreate=False, embedding_config=OPENAI)
        with patch("app.utils.llm.get_embedding_model", return_value=model):
            assert await store.embedding_fingerprint() == "openAI:text-embedding-3-small:1536"

    async def test_default_model_fingerprint(self) -> None:
        store, _, model = _init_store(384, 384, recreate=False)
        with patch("app.utils.llm.get_default_embedding_model", return_value=model):
            fingerprint = await store.embedding_fingerprint()
        assert fingerprint.startswith("default:") and fingerprint.endswith(":384")

    async def test_fingerprint_changes_with_the_model(self) -> None:
        other = {**OPENAI, "configuration": {"model": "text-embedding-3-large"}}
        a, _, model_a = _init_store(1536, 1536, recreate=False, embedding_config=OPENAI)
        b, _, model_b = _init_store(1536, 1536, recreate=False, embedding_config=other)
        with patch("app.utils.llm.get_embedding_model", return_value=model_a):
            fa = await a.embedding_fingerprint()
        with patch("app.utils.llm.get_embedding_model", return_value=model_b):
            fb = await b.embedding_fingerprint()
        assert fa != fb


class TestARecreatedCollectionReachesRunningServices:
    """The indexing service recreates the collection when the model's
    dimension changes. A query or connector service initialised before keeps
    the old model; its searches fail until it re-initialises."""

    @staticmethod
    def _searching_store(collection_dimension: int) -> tuple[EntityVectorStore, MagicMock]:
        db = MagicMock()
        db.get_capabilities.return_value = MagicMock(supports_sparse_vectors=False)
        db.filter_collection = AsyncMock(return_value={})
        db.query_nearest_points = AsyncMock(side_effect=RuntimeError("Vector dimension error"))
        db.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
            name="entities", exists=True, dense_dimension=collection_dimension,
        ))
        store, _ = _store(db)
        store._dense_embeddings.embed_query = MagicMock(return_value=[0.1, 0.2])
        store._query_vector_cache["pricing"] = ([0.1, 0.2], None)
        return store, db

    async def test_a_search_failing_on_a_recreated_collection_resets_the_store(self) -> None:
        store, _ = self._searching_store(collection_dimension=4)
        with pytest.raises(RuntimeError):
            await store.search_entities("pricing", ORG, set(), {"c1"})
        assert store._initialized is False
        assert not store._query_vector_cache

    async def test_a_matching_failure_with_the_dimension_unchanged_keeps_it(self) -> None:
        store, _ = self._searching_store(collection_dimension=2)
        with pytest.raises(RuntimeError):
            await store.search_entities("pricing", ORG, set(), {"c1"})
        assert store._initialized is True

    async def test_the_merge_candidate_search_resets_it_too(self) -> None:
        store, _ = self._searching_store(collection_dimension=4)
        with pytest.raises(RuntimeError):
            await store.find_candidates(["Pricing"], ORG, "topic")
        assert store._initialized is False

    async def test_after_the_reset_the_next_call_reads_the_new_model(self) -> None:
        store, db = self._searching_store(collection_dimension=4)
        with pytest.raises(RuntimeError):
            await store.search_entities("pricing", ORG, set(), {"c1"})

        async def _new_model(embedding_configs: list | None) -> None:
            store._embedding_size = 4
            store._dense_embeddings.embed_query = MagicMock(return_value=[0.1] * 4)

        db.query_nearest_points = AsyncMock(return_value=[[]])
        db.create_index = AsyncMock()
        db.scroll = AsyncMock(return_value=ScrollResult(points=[]))
        with patch.object(store, "_init_embeddings", side_effect=_new_model) as reinit:
            assert await store.search_entities("pricing", ORG, set(), {"c1"}) == []
        reinit.assert_awaited_once()
        request = db.query_nearest_points.await_args.kwargs["requests"][0]
        assert len(request.dense_query) == 4


class TestEntitySearchRidesOutATransientStoreError:
    async def test_a_timeout_then_an_answer_is_a_search_not_a_failure(self) -> None:
        db = MagicMock()
        db.get_capabilities.return_value = MagicMock(supports_sparse_vectors=False)
        db.transient_search_error = MagicMock(return_value=None)
        db.filter_collection = AsyncMock(return_value={})
        db.query_nearest_points = AsyncMock(side_effect=[TimeoutError("search timed out"), [[]]])
        db.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
            name="entities", exists=True, dense_dimension=2,
        ))
        store, _ = _store(db)
        store._query_vector_cache["pricing"] = ([0.1, 0.2], None)

        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            assert await store.search_entities("pricing", ORG, set(), {"c1"}) == []

        assert db.query_nearest_points.await_count == 2
        assert store._initialized is True


async def test_an_embedding_in_flight_across_a_reset_is_not_cached() -> None:
    """A query embedded by the old model, finishing after the store reset for
    a recreated collection, must not be cached: the next search for that text
    would reuse the old dimension and fail until the entry ages out."""
    import asyncio
    import threading

    store, db = TestARecreatedCollectionReachesRunningServices._searching_store(collection_dimension=4)
    store._query_vector_cache.clear()
    started, release = threading.Event(), threading.Event()

    def _old_model_embed(text: str) -> list[float]:
        started.set()
        release.wait(5)
        return [0.1, 0.2]

    store._dense_embeddings.embed_query = MagicMock(side_effect=_old_model_embed)
    in_flight = asyncio.create_task(store._query_vectors("pricing"))
    assert await asyncio.to_thread(started.wait, 5)
    await store._reset_if_collection_changed()
    release.set()
    assert (await in_flight)[0] == [0.1, 0.2]
    assert "pricing" not in store._query_vector_cache


async def test_only_a_failure_of_the_embedding_call_is_noted_as_one() -> None:
    from app.utils.embedding_retry import is_query_embedding_failure

    store, db = TestARecreatedCollectionReachesRunningServices._searching_store(collection_dimension=2)
    store._query_vector_cache.clear()
    store._dense_embeddings.embed_query = MagicMock(side_effect=ValueError("provider"))
    with pytest.raises(ValueError, match="provider") as embedding:
        await store._query_vectors("pricing")
    assert is_query_embedding_failure(embedding.value)

    store._query_vector_cache["pricing"] = ([0.1, 0.2], None)
    db.query_nearest_points = AsyncMock(side_effect=ValueError("store"))
    with pytest.raises(ValueError, match="store") as search:
        await store.search_entities("pricing", ORG, set(), {"c1"})
    assert not is_query_embedding_failure(search.value)


async def test_a_reset_waiting_on_a_reinitialisation_keeps_the_fresh_state() -> None:
    """The dimension check passes while another call re-initialises under the
    lock; once that call has the new model, the waiting reset must not undo it."""
    import asyncio

    store, _ = TestARecreatedCollectionReachesRunningServices._searching_store(collection_dimension=4)
    store._query_vector_cache.clear()
    generation = store._generation
    await store._init_lock.acquire()
    waiting = asyncio.create_task(store._reset_if_collection_changed())
    await asyncio.sleep(0.05)
    # The re-initialisation holding the lock finishes with the new model.
    store._embedding_size, store._initialized = 4, True
    store._init_lock.release()
    await waiting
    assert store._initialized is True
    assert store._generation == generation


async def test_an_entity_search_embeds_the_query_with_the_model_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the BGE query instruction on, the dense query vector is made from the instructed text; the sparse one is not."""
    from app.utils.query_instruction import BGE_QUERY_INSTRUCTION

    monkeypatch.setenv("EMBEDDING_QUERY_INSTRUCTION", "true")
    store, _ = TestARecreatedCollectionReachesRunningServices._searching_store(collection_dimension=4)
    store._query_vector_cache.clear()
    store._dense_embeddings.model = "BAAI/bge-large-en-v1.5"
    store._dense_embeddings.embed_query = MagicMock(return_value=[0.1, 0.2])

    await store._query_vectors("pricing")

    store._dense_embeddings.embed_query.assert_called_once_with(BGE_QUERY_INSTRUCTION + "pricing")
    monkeypatch.setenv("EMBEDDING_QUERY_INSTRUCTION", "false")
    store._query_vector_cache.clear()
    await store._query_vectors("pricing")
    assert store._dense_embeddings.embed_query.call_args.args == ("pricing",)


async def test_toggling_the_query_instruction_does_not_serve_a_stale_cached_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cache is keyed by the text the model sees, so a flag change takes effect without clearing it."""
    from app.utils.query_instruction import BGE_QUERY_INSTRUCTION

    store, _ = TestARecreatedCollectionReachesRunningServices._searching_store(collection_dimension=4)
    store._query_vector_cache.clear()
    store._dense_embeddings.model = "BAAI/bge-large-en-v1.5"
    store._dense_embeddings.embed_query = MagicMock(return_value=[0.1, 0.2])
    monkeypatch.setenv("EMBEDDING_QUERY_INSTRUCTION", "false")
    await store._query_vectors("pricing")
    monkeypatch.setenv("EMBEDDING_QUERY_INSTRUCTION", "true")
    await store._query_vectors("pricing")

    assert store._dense_embeddings.embed_query.call_args.args == (BGE_QUERY_INSTRUCTION + "pricing",)
