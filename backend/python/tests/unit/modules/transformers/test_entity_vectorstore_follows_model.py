"""A running EntityVectorStore follows an embedding model switch.

The store used to read the model config once per process, so after an admin
switched model the indexing service kept writing entity points with the old
one until it restarted, and the rebuild marker kept the old fingerprint
(nightly 37229085638 on ArangoDB: ``default:BAAI/bge-large-en-v1.5:1024``
after the switch to text-embedding-3-small). The query service likewise kept
embedding queries with the model it started with.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import fakeredis.aioredis
import pytest

from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
from app.config.constants.service import config_node_constants
from app.exceptions.indexing_exceptions import VectorStoreError
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.transformers import entity_vectorstore as module
from app.modules.transformers.entity_vectorstore import (
    EMBEDDING_MODEL_FIELD,
    EntityVectorStore,
)
from app.services.vector_db.models import ScrollWindowExceededError, VectorPoint
from app.services.vector_db.precision_guard import PrecisionUnreadable
from app.utils.llm import LLMUnavailableError
from tests.support.embedding_config import (
    another_process,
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

    from app.config.configuration_service import ConfigurationService

ORG = "org-1"
BGE = FakeEmbeddingModel(1.0, 4)
SMALL = FakeEmbeddingModel(2.0, 6)
ADA = FakeEmbeddingModel(3.0, 6)
SMALL_CONFIG = embedding_config("openAI", "text-embedding-3-small")
ADA_CONFIG = embedding_config("openAI", "text-embedding-ada-002")
BROKEN_CONFIG = embedding_config("openAI", "broken")
BGE_FP = f"default:{DEFAULT_EMBEDDING_MODEL}:4"
SMALL_FP = "openAI:text-embedding-3-small:6"
ADA_FP = "openAI:text-embedding-ada-002:6"


class _EndpointDown(FakeEmbeddingModel):
    def embed_query(self, text: str) -> list[float]:
        raise RuntimeError("embedding endpoint down")


class _Held(FakeEmbeddingModel):
    """Blocks document embedding until released, once armed."""

    def __init__(self, value: float, dimension: int) -> None:
        super().__init__(value, dimension)
        self.armed = False
        self.started, self.release = threading.Event(), threading.Event()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.armed:
            self.started.set()
            self.release.wait(5)
        return super().embed_documents(texts)


MODELS: dict[str, FakeEmbeddingModel] = {
    "text-embedding-3-small": SMALL,
    "text-embedding-ada-002": ADA,
    "broken": _EndpointDown(0.0, 6),
}


@pytest.fixture(autouse=True)
def _models() -> Iterator[None]:
    with embedding_models(MODELS), patch("app.utils.llm.get_default_embedding_model", return_value=BGE):
        yield


@pytest.fixture(autouse=True)
def _recreate_lock() -> Iterator[None]:
    with recreate_lock_redis():
        yield


def _store(db: FakeEntityVectorDB, config: ConfigurationService, *, owner: bool = True) -> EntityVectorStore:
    return EntityVectorStore(
        logger=logging.getLogger("entity-model-test"), config_service=config,
        vector_db_service=db, recreate_on_dimension_mismatch=owner,
    )


def _topic(entity_id: str = "t1") -> EntityRecord:
    return EntityRecord(
        entity_id=entity_id, entity_type=EntityType.TOPIC, name=f"Pricing {entity_id}", org_id=ORG,
        connector_ids=["c1"], type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
    )


async def _leader_tick(store: EntityVectorStore) -> str:
    """What the rebuild leader's tick does first: the one call allowed to
    drop a collection another model wrote."""
    return await store.embedding_fingerprint(recreate=True)


def _models_of(db: FakeEntityVectorDB) -> dict[str, tuple[str, float]]:
    return {
        point.payload["metadata"]["entityId"]: (point.payload["metadata"][EMBEDDING_MODEL_FIELD], point.dense_vector[0])
        for point in db.entity_points.values()
    }


class TestWrites:
    async def test_a_switch_reaches_the_next_write(self) -> None:
        """The nightly's case: default model, then text-embedding-3-small."""
        db, config = FakeEntityVectorDB(), config_service()
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert _models_of(db) == {"t1": (BGE_FP, BGE.value)}

        await switch_embedding_model(config, SMALL_CONFIG)
        with pytest.raises(VectorStoreError, match="dimension 4"):
            await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert await _leader_tick(store) == SMALL_FP
        outcome = await store.upsert_entities_batch([_topic()], merge_membership=False)

        assert outcome.written == 1
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}
        assert db.dimension == SMALL.dimension
        assert await store.embedding_fingerprint() == SMALL_FP

    async def test_a_same_dimension_switch_recreates_the_collection(self) -> None:
        """Re-embedding in place would leave the old model's points answering
        new-model queries until the rebuild reached them."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic("t1"), _topic("t2")], merge_membership=False)

        await switch_embedding_model(config, ADA_CONFIG)
        assert await _leader_tick(store) == ADA_FP
        await store.upsert_entities_batch([_topic("t1")], merge_membership=False)

        assert db.deletions == 1
        assert _models_of(db) == {"t1": (ADA_FP, ADA.value)}

    @pytest.mark.parametrize(("provider", "model"), [
        ("openAICompatible", "azure/text-embedding-3-small"),
        ("azureOpenAI", "text-embedding-3-small"),
        ("openAICompatible", "Text-Embedding-3-Small"),
    ])
    async def test_the_same_model_from_another_provider_keeps_the_collection(self, provider: str, model: str) -> None:
        """Any replica goes on writing at once, and nothing is embedded again: the vectors are the same model's."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic("t1")], merge_membership=False)

        with embedding_models({**MODELS, model: SMALL}):
            await switch_embedding_model(config, embedding_config(provider, model))
            outcome = await store.upsert_entities_batch([_topic("t1"), _topic("t2")], merge_membership=False)
            fingerprint = await _leader_tick(store)

        assert db.deletions == 0
        assert (outcome.written, outcome.unchanged) == (1, 1)
        assert fingerprint == f"{provider}:{model}:6"
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value), "t2": (fingerprint, SMALL.value)}

    async def test_a_query_store_serves_the_same_model_from_another_provider(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
        reader = _store(db, another_process(config), owner=False)

        with embedding_models({**MODELS, "azure/text-embedding-3-small": SMALL}):
            await switch_embedding_model(config, embedding_config("openAICompatible", "azure/text-embedding-3-small"))
            assert await reader.embedding_fingerprint() == "openAICompatible:azure/text-embedding-3-small:6"
        assert db.deletions == 0

    async def test_another_model_from_another_provider_still_recreates(self) -> None:
        """A gateway prefix does not make two models one."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        with embedding_models({**MODELS, "azure/text-embedding-ada-002": ADA}):
            await switch_embedding_model(config, embedding_config("openAICompatible", "azure/text-embedding-ada-002"))
            with pytest.raises(VectorStoreError, match="embedded by openAI:text-embedding-3-small"):
                await store.embedding_fingerprint()
            await _leader_tick(store)
        assert db.deletions == 1

    async def test_only_the_rebuild_leader_drops_the_collection(self) -> None:
        """Every indexing replica owns the collection, but one dropping it
        after another had refilled part of it would lose those points."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        await switch_embedding_model(config, ADA_CONFIG)
        with pytest.raises(VectorStoreError, match="embedded by openAI:text-embedding-3-small"):
            await store.embedding_fingerprint()
        assert db.deletions == 0
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}

    async def test_points_from_before_the_model_was_recorded_do_not_hide_the_others(self, monkeypatch) -> None:
        """Older points scroll first on OpenSearch and Redis; the probe pages past them."""
        monkeypatch.setattr(module, "_MODEL_PROBE_PAGE", 10)
        db, config = FakeEntityVectorDB(), config_service(ADA_CONFIG)
        await _store(db, config).upsert_entities_batch([_topic(f"t{i}") for i in range(120)], merge_membership=False)
        for point in list(db.points.values())[:119]:
            del point.payload["metadata"][EMBEDDING_MODEL_FIELD]

        await switch_embedding_model(config, SMALL_CONFIG)
        with pytest.raises(VectorStoreError, match="embedded by openAI:text-embedding-ada-002"):
            await _store(db, config, owner=False).embedding_fingerprint()
        assert db.deletions == 0

    @staticmethod
    def _window(db: FakeEntityVectorDB, monkeypatch: pytest.MonkeyPatch, ceiling: int) -> None:
        """Pages past ``ceiling`` refused, as Redis refuses offsets past its window."""
        scroll = db.scroll

        async def window(*args: object, offset: str | None = None, **kwargs: object) -> object:
            if int(offset or 0) >= ceiling:
                raise ScrollWindowExceededError("past MAXSEARCHRESULTS")
            return await scroll(*args, offset=offset, **kwargs)

        monkeypatch.setattr(db, "scroll", window)

    async def _old_model_at(self, index: int, total: int) -> tuple[FakeEntityVectorDB, ConfigurationService]:
        db, config = FakeEntityVectorDB(), config_service(ADA_CONFIG)
        await _store(db, config).upsert_entities_batch(
            [_topic(f"t{i}") for i in range(total)], merge_membership=False,
        )
        for i, point in enumerate(db.points.values()):
            if i != index:
                del point.payload["metadata"][EMBEDDING_MODEL_FIELD]
        await switch_embedding_model(config, SMALL_CONFIG)
        return db, config

    async def test_the_last_page_inside_the_window_is_read(self, monkeypatch) -> None:
        monkeypatch.setattr(module, "_MODEL_PROBE_PAGE", 2)
        db, config = await self._old_model_at(5, total=8)
        self._window(db, monkeypatch, ceiling=6)

        with pytest.raises(VectorStoreError, match="embedded by openAI:text-embedding-ada-002"):
            await _store(db, config, owner=False).embedding_fingerprint()
        assert db.deletions == 0

    async def test_past_the_window_the_model_is_unknown(self, monkeypatch, caplog) -> None:
        monkeypatch.setattr(module, "_MODEL_PROBE_PAGE", 2)
        db, config = await self._old_model_at(7, total=8)
        self._window(db, monkeypatch, ceiling=6)

        with caplog.at_level(logging.WARNING, logger="entity-model-test"):
            assert await _store(db, config, owner=False)._model_of_a_stored_point() is None
        assert any("cannot read further" in r.getMessage() for r in caplog.records)

    async def test_any_other_failed_page_fails_the_probe(self, monkeypatch) -> None:
        monkeypatch.setattr(module, "_MODEL_PROBE_PAGE", 2)
        db, config = await self._old_model_at(7, total=8)
        scroll = db.scroll

        async def timeout_on_page_two(*args: object, offset: str | None = None, **kwargs: object) -> object:
            if offset:
                raise TimeoutError("scroll timed out")
            return await scroll(*args, offset=offset, **kwargs)

        monkeypatch.setattr(db, "scroll", timeout_on_page_two)
        store = _store(db, config, owner=False)
        with pytest.raises(TimeoutError):
            await store.embedding_fingerprint()
        assert not store._initialized

    async def test_points_from_before_the_model_was_recorded_keep_the_collection(self) -> None:
        """Their model is unknown; the rebuild re-embeds them in place."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        for point in db.points.values():
            del point.payload["metadata"][EMBEDDING_MODEL_FIELD]

        fresh = _store(db, config)
        assert await fresh.embedding_fingerprint() == SMALL_FP
        assert db.deletions == 0

    async def test_a_write_embedded_across_the_switch_is_not_stored(self) -> None:
        held = _Held(SMALL.value, SMALL.dimension)
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        with embedding_models({**MODELS, "text-embedding-3-small": held}):
            assert await store.embedding_fingerprint() == SMALL_FP
            held.armed = True
            write = asyncio.create_task(store.upsert_entities_batch([_topic()], merge_membership=False))
            assert await asyncio.to_thread(held.started.wait, 5)
            await switch_embedding_model(config, ADA_CONFIG)
            assert await store.embedding_fingerprint() == ADA_FP
            held.release.set()
            outcome = await write

        assert (outcome.written, outcome.failed) == (0, 1)
        assert db.points == {}
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        assert _models_of(db) == {"t1": (ADA_FP, ADA.value)}

    async def test_a_new_model_that_cannot_start_stops_writes_until_fixed(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic("t1")], merge_membership=False)

        await switch_embedding_model(config, BROKEN_CONFIG)
        with pytest.raises(RuntimeError, match="endpoint down"):
            await store.upsert_entities_batch([_topic("t2")], merge_membership=False)
        assert set(_models_of(db)) == {"t1"}

        # A corrected config is tried at once, not after the retry window.
        await switch_embedding_model(config, ADA_CONFIG)
        assert await _leader_tick(store) == ADA_FP
        await store.upsert_entities_batch([_topic("t2")], merge_membership=False)
        assert _models_of(db)["t2"] == (ADA_FP, ADA.value)


class TestQueries:
    async def test_a_query_store_embeds_queries_with_the_new_model(self) -> None:
        db, config = FakeEntityVectorDB(SMALL.dimension), config_service(SMALL_CONFIG)
        reader = _store(db, config, owner=False)
        await reader.search_entities("pricing", ORG, set(), {"c1"})
        before_switch = len(db.searches)

        await switch_embedding_model(config, ADA_CONFIG)
        await reader.search_entities("pricing", ORG, set(), {"c1"})

        # A search makes one request per pass, so compare per search.
        assert {request.dense_query[0] for request in db.searches[:before_switch]} == {SMALL.value}
        assert {request.dense_query[0] for request in db.searches[before_switch:]} == {ADA.value}
        assert db.deletions == 0


    async def test_a_query_store_waits_while_the_collection_holds_the_old_model(self, monkeypatch) -> None:
        """Same dimension, so the old vectors would answer without an error."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        indexing = _store(db, config)
        await indexing.upsert_entities_batch([_topic()], merge_membership=False)
        reader = _store(db, config, owner=False)
        await reader.search_entities("pricing", ORG, set(), {"c1"})

        await switch_embedding_model(config, ADA_CONFIG)
        with pytest.raises(VectorStoreError, match="indexing service recreates it"):
            await reader.search_entities("pricing", ORG, set(), {"c1"})
        assert db.deletions == 0

        assert await _leader_tick(indexing) == ADA_FP
        monkeypatch.setattr(module, "_INIT_RETRY_SECONDS", 0.0)
        await reader.search_entities("pricing", ORG, set(), {"c1"})
        assert db.searches[-1].dense_query[0] == ADA.value


class TestReplicas:
    """Two indexing processes over one collection, each with its own config
    cache, as Helm's default two replicas run."""

    async def test_a_replica_with_a_stale_model_cannot_overwrite_the_new_points(self) -> None:
        db, config_a = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        config_b = another_process(config_a)
        leader, other = _store(db, config_a), _store(db, config_b)
        await leader.upsert_entities_batch([_topic()], merge_membership=False)
        await other.upsert_entities_batch([_topic("t2")], merge_membership=False)

        # B misses the notification, so its cache still names the old model.
        await switch_embedding_model(config_a, ADA_CONFIG)
        assert await _leader_tick(leader) == ADA_FP
        await leader.upsert_entities_batch([_topic()], merge_membership=False)

        outcome = await other.upsert_entities_batch([_topic()], merge_membership=False)

        assert (outcome.written, outcome.failed) == (0, 1)
        assert _models_of(db) == {"t1": (ADA_FP, ADA.value)}

    async def test_the_refused_replica_follows_the_new_model_next(self) -> None:
        db, config_a = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        config_b = another_process(config_a)
        leader, other = _store(db, config_a), _store(db, config_b)
        await other.upsert_entities_batch([_topic("t2")], merge_membership=False)
        await switch_embedding_model(config_a, ADA_CONFIG)
        assert await _leader_tick(leader) == ADA_FP

        assert (await other.upsert_entities_batch([_topic()], merge_membership=False)).failed == 1
        await other.upsert_entities_batch([_topic()], merge_membership=False)
        assert _models_of(db) == {"t1": (ADA_FP, ADA.value)}


    async def test_a_stale_replica_that_cannot_read_the_config_does_not_write(self) -> None:
        """The case the write check exists for, with the store unreachable at
        the moment of the write: the stale replica must not assume its model."""
        db, config_a = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        config_b = another_process(config_a)
        leader, other = _store(db, config_a), _store(db, config_b)
        await other.upsert_entities_batch([_topic("t2")], merge_membership=False)
        await switch_embedding_model(config_a, ADA_CONFIG)
        assert await _leader_tick(leader) == ADA_FP
        await leader.upsert_entities_batch([_topic()], merge_membership=False)

        with patch.object(config_b.store, "get_key", side_effect=RuntimeError("kv store timed out")):
            with pytest.raises(PrecisionUnreadable):  # nobody knows what the index holds: raised for a retry, not counted
                await other.upsert_entities_batch([_topic()], merge_membership=False)

        assert _models_of(db) == {"t1": (ADA_FP, ADA.value)}


class TestFreshInstall:
    """The rebuild leader creates the collection with the default model before
    an admin configures one; the configured model has another dimension."""

    async def _created_before_any_model(self) -> tuple[FakeEntityVectorDB, ConfigurationService, EntityVectorStore]:
        db, config = FakeEntityVectorDB(), config_service()
        leader = _store(db, config)
        assert await _leader_tick(leader) == BGE_FP
        await leader.collection_stamp()
        assert db.dimension == BGE.dimension and not db.entity_points
        return db, config, leader

    async def test_the_first_write_recreates_it_for_the_configured_model(self) -> None:
        db, config, _ = await self._created_before_any_model()
        replica = _store(db, another_process(config))
        await switch_embedding_model(config, SMALL_CONFIG)

        outcome = await replica.upsert_entities_batch([_topic()], merge_membership=False)

        assert outcome.written == 1
        assert db.dimension == SMALL.dimension
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}

    async def test_the_leader_restamps_the_recreated_collection(self) -> None:
        db, config, leader = await self._created_before_any_model()
        old_stamp = db.stamp
        await switch_embedding_model(config, SMALL_CONFIG)
        await _store(db, another_process(config)).upsert_entities_batch([_topic()], merge_membership=False)

        assert await _leader_tick(leader) == SMALL_FP
        assert await leader.collection_stamp() != old_stamp
        assert db.deletions == 1
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}

    async def test_a_query_service_leaves_it_to_indexing(self) -> None:
        db, config, _ = await self._created_before_any_model()
        reader = _store(db, another_process(config), owner=False)
        await switch_embedding_model(config, SMALL_CONFIG)

        with pytest.raises(VectorStoreError, match="indexing service recreates it"):
            await reader.search_entities("pricing", ORG, set(), {"c1"})
        assert (db.deletions, db.dimension) == (0, BGE.dimension)

    async def test_a_collection_holding_entities_waits_for_the_leader(self, caplog) -> None:
        db, config, leader = await self._created_before_any_model()
        await leader.upsert_entities_batch([_topic()], merge_membership=False)
        replica = _store(db, another_process(config))
        await switch_embedding_model(config, SMALL_CONFIG)

        with caplog.at_level(logging.ERROR, logger="entity-model-test"), \
                pytest.raises(VectorStoreError, match="dimension 4"):
            await replica.upsert_entities_batch([_topic()], merge_membership=False)

        assert (db.deletions, db.dimension) == (0, BGE.dimension)
        assert _models_of(db) == {"t1": (BGE_FP, BGE.value)}
        assert any("rebuild leader" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)


OLD = FakeEmbeddingModel(4.0, 4)
OLD_CONFIG = embedding_config("openAI", "old-model")


class TestAStaleModelDropsNothing:
    """A process that missed the change notification still holds the old
    model in its config cache. Judged against that model, the collection
    another replica recreated for the new one looks mismatched."""

    @pytest.fixture(autouse=True)
    def _old_model(self) -> Iterator[None]:
        with embedding_models({**MODELS, "old-model": OLD}):
            yield

    async def _recreated_by_a_replica(self) -> tuple[FakeEntityVectorDB, EntityVectorStore]:
        db, config = FakeEntityVectorDB(), config_service(OLD_CONFIG)
        leader = _store(db, config)
        await _leader_tick(leader)
        await leader.collection_stamp()
        replica_config = another_process(config)
        # Only the replica hears of the change.
        await switch_embedding_model(replica_config, SMALL_CONFIG)
        await _store(db, replica_config).upsert_entities_batch([_topic()], merge_membership=False)
        assert db.dimension == SMALL.dimension
        return db, leader

    async def test_the_leader_takes_the_stored_model_instead_of_dropping(self) -> None:
        db, leader = await self._recreated_by_a_replica()
        old_fp = await _leader_tick(leader)
        assert old_fp.endswith(":4")

        await leader.collection_stamp()

        assert db.dimension == SMALL.dimension
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}
        assert db.deletions == 1
        assert await leader.embedding_fingerprint() == SMALL_FP

    async def test_a_replica_reinitialising_drops_nothing_and_takes_the_stored_model(self) -> None:
        db, stale = await self._recreated_by_a_replica()
        stale._invalidate()  # as a failed search on the recreated collection does
        db.points.clear()  # written, but not yet visible to a search (OpenSearch)

        with pytest.raises(VectorStoreError, match="changed while the entity store was initialising"):
            await stale.upsert_entities_batch([_topic("t2")], merge_membership=False)
        assert (db.deletions, db.dimension) == (1, SMALL.dimension)

        assert (await stale.upsert_entities_batch([_topic("t2")], merge_membership=False)).written == 1
        assert db.dimension == SMALL.dimension


class TestOneRecreateAtATime:
    """The vector stores delete a collection by name only, so drops and
    re-creates by different replicas are serialised by a Redis lock."""

    async def test_a_replica_racing_a_recreate_does_not_lose_its_write(self, monkeypatch) -> None:
        db, config = FakeEntityVectorDB(BGE.dimension), config_service(SMALL_CONFIG)
        first, second = _store(db, config), _store(db, another_process(config))
        delete = db.delete_collection
        raced: list[object] = []

        async def delete_while_another_writes(collection_name: str) -> None:
            # The second replica found the same mismatch and writes now, between
            # the first one's last read and its drop.
            try:
                raced.append(await second.upsert_entities_batch([_topic("t2")], merge_membership=False))
            except VectorStoreError as exc:
                raced.append(exc)
            await delete(collection_name)

        monkeypatch.setattr(db, "delete_collection", delete_while_another_writes)
        assert (await first.upsert_entities_batch([_topic("t1")], merge_membership=False)).written == 1

        assert isinstance(raced[0], VectorStoreError) and "being recreated" in str(raced[0])
        monkeypatch.setattr(module, "_INIT_RETRY_SECONDS", 0.0)
        assert (await second.upsert_entities_batch([_topic("t2")], merge_membership=False)).written == 1
        assert set(_models_of(db)) == {"t1", "t2"}
        assert db.deletions == 1

    async def test_an_entity_written_before_the_lock_keeps_the_collection(self, monkeypatch) -> None:
        """An old-model write in flight lands after the emptiness check: the
        collection then holds entities and is left to the leader."""
        db, config = FakeEntityVectorDB(BGE.dimension), config_service(SMALL_CONFIG)
        acquire = module.RebuildJobLock.try_acquire

        async def a_write_lands_first(lock: module.RebuildJobLock) -> bool:
            db.points["late"] = VectorPoint(
                id="late", dense_vector=[BGE.value] * BGE.dimension,
                payload={"metadata": {"entityId": "late", "entityType": "topic", "orgId": ORG}},
            )
            return await acquire(lock)

        monkeypatch.setattr(module.RebuildJobLock, "try_acquire", a_write_lands_first)
        with pytest.raises(VectorStoreError, match="received entities while it was being recreated"):
            await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
        assert (db.deletions, db.dimension) == (0, BGE.dimension)
        assert "late" in db.points

    async def test_while_another_replica_holds_the_lock_nothing_is_dropped(self) -> None:
        db, config = FakeEntityVectorDB(BGE.dimension), config_service(SMALL_CONFIG)
        with recreate_lock_redis() as server:
            await fakeredis.aioredis.FakeRedis(server=server).set(module._recreate_lock_key("entities"), "another-replica")
            with pytest.raises(VectorStoreError, match="being recreated"):
                await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
        assert (db.deletions, db.dimension) == (0, BGE.dimension)

    async def test_the_lock_is_released_after_a_recreate_and_after_a_failed_one(self, monkeypatch) -> None:
        db, config = FakeEntityVectorDB(BGE.dimension), config_service(SMALL_CONFIG)
        with recreate_lock_redis() as server:
            redis = fakeredis.aioredis.FakeRedis(server=server)
            # Scoped to the failing write alone: ``monkeypatch.undo()`` would also undo the suite's defaults.
            with patch.object(db, "create_collection", AsyncMock(side_effect=RuntimeError("create failed"))), \
                    pytest.raises(RuntimeError, match="create failed"):
                await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
            assert await redis.get(module._recreate_lock_key("entities")) is None

            assert (await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)).written == 1
            assert await redis.get(module._recreate_lock_key("entities")) is None
        assert db.dimension == SMALL.dimension

    async def test_without_redis_nothing_is_dropped(self) -> None:
        db, config = FakeEntityVectorDB(BGE.dimension), config_service(SMALL_CONFIG)
        with patch.object(module, "redis_from_config_service", AsyncMock(side_effect=ConnectionError("redis down"))), \
                pytest.raises(ConnectionError):
            await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
        assert (db.deletions, db.dimension) == (0, BGE.dimension)


class TestRecreateOnSwitch:
    @pytest.mark.parametrize("held", [True, False])
    async def test_only_a_plug_ins_hold_starts_no_retry_window(self, held: bool, monkeypatch) -> None:
        store = _store(FakeEntityVectorDB(), config_service(SMALL_CONFIG))
        monkeypatch.setattr("app.modules.transformers.entity_vectorstore.embedding_held", AsyncMock(return_value=held))
        with patch.object(store, "_init_embeddings", AsyncMock(side_effect=LLMUnavailableError("paused", sent=False))), \
                pytest.raises(LLMUnavailableError):
            await store.embedding_fingerprint()
        if held:
            assert (await store.upsert_entities_batch([_topic()], merge_membership=False)).written == 1  # the hold ended
        else:
            with pytest.raises(VectorStoreError, match="failed recently"):
                await store.upsert_entities_batch([_topic()], merge_membership=False)

    async def test_a_failed_point_read_fails_the_switch_and_is_retried(self, monkeypatch) -> None:
        """An unread collection may still hold the old model's vectors, so the
        new model is not adopted on the strength of a failed read."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        await switch_embedding_model(config, ADA_CONFIG)
        with patch.object(db, "scroll", side_effect=RuntimeError("scroll timed out")):
            with pytest.raises(RuntimeError, match="scroll timed out"):
                await store.embedding_fingerprint()
            assert store._initialized is False
            with pytest.raises(VectorStoreError, match="retrying later"):
                await store.embedding_fingerprint()
        assert db.deletions == 0

        monkeypatch.setattr(module, "_INIT_RETRY_SECONDS", 0.0)
        assert await _leader_tick(store) == ADA_FP
        assert (db.deletions, db.points) == (1, {})

    async def test_the_config_version_changes_without_initialising(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        before = await store.embedding_config_version()
        await switch_embedding_model(config, ADA_CONFIG)
        assert await store.embedding_config_version() not in (None, before)
        assert db.dimension is None


class TestConfigReads:
    async def test_calls_read_the_cached_config_not_the_store(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        reads = 0
        real_get_key = config.store.get_key

        async def _counting_get_key(key: str, **kwargs: object) -> object:
            nonlocal reads
            # The embedding config, the epoch pointer and the precision pin; the region pin (MG-15) is a document of
            # its own and not counted.
            if key == config_node_constants.AI_MODELS.value or key.startswith("/services/vectordb/embedding_"):
                reads += 1
            return await real_get_key(key, **kwargs)

        with patch.object(config.store, "get_key", side_effect=_counting_get_key):
            for _ in range(3):
                await store.search_entities("pricing", ORG, set(), {"c1"})
            assert reads == 1
            # A write reads the store a few times per batch, before it upserts.
            per_batch = []
            for entity_id in ("t1", "t2", "t3"):
                before = reads
                await store.upsert_entities_batch([_topic(entity_id)], merge_membership=False)
                per_batch.append(reads - before)
            # The config re-read, the epoch pointer and the pin, each fresh; the first batch also creates the epoch.
            assert per_batch == [4, 3, 3]

    async def test_a_missed_notification_is_caught_by_the_periodic_read(self, monkeypatch) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        await switch_embedding_model(config, ADA_CONFIG, notify=False)
        assert await store.embedding_fingerprint() == SMALL_FP

        monkeypatch.setattr(module, "_CONFIG_RECHECK_SECONDS", 0.0)
        assert await _leader_tick(store) == ADA_FP

    async def test_an_unreadable_config_keeps_the_model_and_the_collection(self, monkeypatch) -> None:
        """A failed read must not look like "no model configured", which would
        switch to the default model and recreate the collection. A write is
        refused, though: it cannot confirm the collection is still its model's."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic("t1")], merge_membership=False)

        monkeypatch.setattr(module, "_CONFIG_RECHECK_SECONDS", 0.0)
        with patch.object(config.store, "get_key", side_effect=RuntimeError("kv store down")):
            assert await store.embedding_fingerprint() == SMALL_FP
            await store.search_entities("pricing", ORG, set(), {"c1"})
            with pytest.raises(PrecisionUnreadable):
                await store.upsert_entities_batch([_topic("t2")], merge_membership=False)

        assert db.deletions == 0
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}
        await store.upsert_entities_batch([_topic("t2")], merge_membership=False)
        assert _models_of(db)["t2"] == (SMALL_FP, SMALL.value)

    async def test_an_unchanged_model_with_new_credentials_keeps_the_collection(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        await switch_embedding_model(config, embedding_config("openAI", "text-embedding-3-small", apiKey="rotated"))
        outcome = await store.upsert_entities_batch([_topic()], merge_membership=False)

        assert db.deletions == 0
        assert outcome.unchanged == 1

    async def test_the_gpu_switch_builds_a_new_client_and_keeps_the_collection(self) -> None:
        """The client's timeout and batch size follow the switch, so one built before it must not stay in use."""
        def server(**configuration: object) -> dict[str, object]:
            return embedding_config(
                "openAICompatible", "text-embedding-3-small", endpoint="http://10.0.0.5:8000/v1", **configuration,
            )

        db, config = FakeEntityVectorDB(), config_service(server(servedOnGpu=True))
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        with patch("app.utils.llm.get_embedding_model", return_value=SMALL) as built:
            await switch_embedding_model(config, server(servedOnGpu=False))
            outcome = await store.upsert_entities_batch([_topic()], merge_membership=False)

        built.assert_called_once()
        assert db.deletions == 0
        assert outcome.unchanged == 1


class TestACollectionChangedFromOutside:
    """The store sets its collection up when it initialises. One dropped or
    recreated afterwards (by hand, or by a records rebuild in a release that
    took the entity index with it) stayed as it was left until a restart."""

    async def test_a_dropped_collection_is_created_again(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await db.delete_collection("entities")
        assert (await store.upsert_entities_batch([_topic()], merge_membership=False)).failed == 1

        await store.ensure_collection()
        outcome = await store.upsert_entities_batch([_topic()], merge_membership=False)

        assert db.dimension == SMALL.dimension
        assert outcome.written == 1

    async def test_a_collection_recreated_at_another_dimension_is_replaced(self) -> None:
        """The old rebuild recreated it at the dimension the manifest recorded
        when it was adopted, which a model change since had left behind."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await db.delete_collection("entities")
        db.dimension = BGE.dimension

        await store.ensure_collection()

        assert db.dimension == SMALL.dimension

    async def test_a_healthy_collection_keeps_its_points(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        await store.ensure_collection()

        assert db.deletions == 0
        assert _models_of(db) == {"t1": (SMALL_FP, SMALL.value)}

    async def test_a_store_that_does_not_own_the_collection_never_drops_it(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config, owner=False)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await db.delete_collection("entities")
        db.dimension = BGE.dimension

        with pytest.raises(VectorStoreError, match="dimension 4"):
            await store.ensure_collection()

        assert db.deletions == 1 and db.dimension == BGE.dimension


class TestCollectionStamp:
    """A token kept in the collection as a point of its own, so it is gone
    exactly when the collection's points are. The rebuild puts it in its
    marker: a count cannot tell an emptied collection that indexing has since
    written a few points to from one that holds everything."""

    async def test_it_is_written_once_and_read_back(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        db.upsert_points = AsyncMock(wraps=db.upsert_points)

        stamp = await store.collection_stamp()

        assert stamp == db.stamp and not stamp.isdigit()
        assert [await store.collection_stamp() for _ in range(3)] == [stamp] * 3
        db.upsert_points.assert_awaited_once()
        assert await _store(db, config).collection_stamp() == stamp

    async def test_it_is_not_one_of_the_entities(self) -> None:
        """Deletes are checked on the real backends, whose filters they use."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        stamp = await store.collection_stamp()

        await store.upsert_entities_batch([_topic("t1"), _topic("t2")], merge_membership=False)
        refs, _ = await store.page_entity_points(ORG, [t.value for t in EntityType])

        assert sorted(ref.entity_id for ref in refs) == ["t1", "t2"]
        assert await store._model_of_a_stored_point() == SMALL_FP
        assert await store.collection_stamp() == stamp

    async def test_search_never_returns_it(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.collection_stamp()
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        hits = await store.search_entities("pricing", ORG, set(), {"c1"})

        assert [hit["entityId"] for hit in hits] == ["t1"]

    async def test_a_dropped_collection_is_set_up_again_under_a_new_stamp(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        first = await store.collection_stamp()
        await db.delete_collection("entities")

        second = await store.collection_stamp()

        assert second != first and db.stamp == second
        assert db.dimension == SMALL.dimension

    async def test_a_collection_recreated_from_outside_gets_a_new_stamp(self) -> None:
        """Even once indexing has written points to it: they do not bring
        back what the old collection held."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        first = await store.collection_stamp()
        await db.delete_collection("entities")
        db.dimension = SMALL.dimension
        await store.upsert_entities_batch([_topic()], merge_membership=False)

        second = await store.collection_stamp()

        assert second != first
        assert _models_of_entities(db) == {"t1": (SMALL_FP, SMALL.value)}

    async def test_a_recreation_for_a_new_model_gets_a_new_stamp(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        first = await store.collection_stamp()

        await switch_embedding_model(config, embedding_config("openAI", "text-embedding-3-small-wide"))
        with embedding_models({**MODELS, "text-embedding-3-small-wide": FakeEmbeddingModel(4.0, 8)}):
            await _leader_tick(store)
            second = await store.collection_stamp()

        assert db.dimension == 8 and second != first

    async def test_a_read_that_fails_is_not_a_missing_stamp(self) -> None:
        """Stamping anew on a failed read would re-run every pass each time
        the vector DB stumbled."""
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        stamp = await store.collection_stamp()

        with patch.object(db, "retrieve_points", side_effect=RuntimeError("vector db timeout")), \
                pytest.raises(RuntimeError, match="vector db timeout"):
            await store.collection_stamp()

        assert db.stamp == stamp

    async def test_a_stamp_that_cannot_be_written_is_not_handed_out(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.embedding_fingerprint()

        with patch.object(db, "upsert_points", side_effect=RuntimeError("vector db down")), \
                pytest.raises(RuntimeError, match="vector db down"):
            await store.collection_stamp()

        assert db.stamp is None
        assert await store.collection_stamp() == db.stamp

    async def test_a_store_that_does_not_own_the_collection_does_not_replace_it(self) -> None:
        db, config = FakeEntityVectorDB(), config_service(SMALL_CONFIG)
        store = _store(db, config, owner=False)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await db.delete_collection("entities")
        db.dimension = BGE.dimension

        with pytest.raises(VectorStoreError, match="dimension 4"):
            await store.collection_stamp()

        assert db.stamp is None and db.dimension == BGE.dimension


def _models_of_entities(db: FakeEntityVectorDB) -> dict[str, tuple[str, float]]:
    return {
        point.payload["metadata"]["entityId"]: (point.payload["metadata"][EMBEDDING_MODEL_FIELD], point.dense_vector[0])
        for point in db.entity_points.values()
    }


class _SchemaBoundDB(FakeEntityVectorDB):
    """Refuses a filter on a field it holds no index for: the strict reading
    of a backend whose index is its schema (Redis)."""

    def __init__(self) -> None:
        super().__init__()
        self.indexes: set[str] = set()

    async def delete_collection(self, collection_name: str) -> None:
        await super().delete_collection(collection_name)
        self.indexes.clear()

    async def create_index(self, collection_name: str, field_name: str, field_schema: dict) -> None:
        await super().create_index(collection_name, field_name, field_schema)
        self.indexes.add(field_name)

    async def scroll(self, collection_name: str, scroll_filter: dict, *args: object, **kwargs: object) -> object:
        missing = sorted(set(scroll_filter["must"]) - self.indexes)
        if missing:
            raise RuntimeError(f"Unknown field {missing}")
        return await super().scroll(collection_name, scroll_filter, *args, **kwargs)


class TestACollectionWithoutItsPayloadIndexes:
    """As a records rebuild left the entities collection in a release that
    took it along: created through the records registry, so without the
    entity indexes. The stored-model check filters on one of them and ran
    before they were ensured."""

    @staticmethod
    async def _recreated_from_outside(db: _SchemaBoundDB) -> None:
        await db.delete_collection("entities")
        db.dimension = SMALL.dimension

    async def test_a_restarted_store_initialises_on_it(self) -> None:
        db, config = _SchemaBoundDB(), config_service(SMALL_CONFIG)
        await _store(db, config).upsert_entities_batch([_topic()], merge_membership=False)
        await self._recreated_from_outside(db)

        restarted = _store(db, config)
        outcome = await restarted.upsert_entities_batch([_topic()], merge_membership=False)

        assert outcome.written == 1
        assert {"metadata.entityType", "metadata.entityId", "metadata.level"} <= db.indexes
        refs, _ = await restarted.page_entity_points(ORG, ["topic"])
        assert [ref.entity_id for ref in refs] == ["t1"]

    async def test_the_running_store_gives_it_its_indexes_back_when_it_stamps_it(self) -> None:
        db, config = _SchemaBoundDB(), config_service(SMALL_CONFIG)
        store = _store(db, config)
        await store.upsert_entities_batch([_topic()], merge_membership=False)
        await self._recreated_from_outside(db)

        await store.collection_stamp()

        assert {"metadata.orgId", "metadata.entityType", "metadata.entityId", "metadata.level"} <= db.indexes
        assert db.deletions == 1
