"""A saved Ollama dimension must not resize an existing embedding space."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.models import CollectionConfig, VectorCollectionInfo
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.support.vector_db import make_config_service


@pytest.mark.parametrize("path", ["indexing", "retrieval", "entities"])
async def test_saved_dimensions_keep_existing_collection_usable(path, monkeypatch) -> None:
    config = {"provider": "ollama", "isDefault": True, "configuration": {
        "model": "embeddinggemma", "dimensions": 512,
    }}
    vdb = AsyncMock()
    vdb.get_collection_info.side_effect = lambda name: VectorCollectionInfo(
        name=name, exists=True, dense_dimension=768,
    )
    registry = CollectionRegistry(
        vector_db_service=vdb,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(make_config_service(), MagicMock()),
        logger=MagicMock(),
    )
    requests = []

    def build_model(provider, effective, *_args, **_kwargs) -> MagicMock:
        assert provider == "ollama"
        dimension = effective["configuration"].get("dimensions", 768)
        requests.append(dimension)
        model = MagicMock(model="embeddinggemma")
        model.aembed_query = AsyncMock(return_value=[0.1] * dimension)
        return model

    # build_embeddings resolves the provider client through app.utils.llm.
    monkeypatch.setattr("app.utils.llm.get_embedding_model", build_model)
    monkeypatch.setattr("app.utils.llm.require_embeddings_placement", AsyncMock())

    if path == "indexing":
        from app.modules.transformers import vectorstore as module

        store = module.VectorStore.__new__(module.VectorStore)
        store.logger = MagicMock()
        store.collection_registry = registry
        store.config_service = make_config_service()
        store._ensure_sparse_embeddings = AsyncMock()
        monkeypatch.setattr(module, "_model_window", AsyncMock(return_value=2048))
        await store._build_embedding_model([config], "saved-config")
        model = store.dense_embeddings
    elif path == "retrieval":
        from app.modules.retrieval import retrieval_service as module

        store = module.RetrievalService.__new__(module.RetrievalService)
        store.logger = MagicMock()
        store.collection_registry = registry
        store.config_service = AsyncMock()
        store.config_service.get_config.return_value = {"embedding": [config]}
        store._cached_dense_embeddings = None
        store._embedding_model_lock = asyncio.Lock()
        model = await store.get_embedding_model_instance()
    else:
        from app.modules.transformers import entity_vectorstore as module

        store = module.EntityVectorStore.__new__(module.EntityVectorStore)
        store.config_service = make_config_service()
        store.vector_db_service = vdb
        store.collection_name = "entities"
        store._width_reads = {}
        model = await store._build_dense_embeddings(config)

    vector = await model.aembed_query("existing document or search query")
    # Exercise the real dimension guard, rather than just checking kwargs.
    assert await registry.ensure_collection(RecordContext(org_id="org"), len(vector)) == "records"
    assert requests == [768]
    assert config["configuration"]["dimensions"] == 512
    vdb.delete_collection.assert_not_called()
    vdb.create_collection.assert_not_called()


def _registry(vdb) -> CollectionRegistry:
    return CollectionRegistry(
        vector_db_service=vdb,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(make_config_service(), MagicMock()),
        logger=MagicMock(),
    )


def _widths(widths: list[int]) -> AsyncMock:
    """A vector DB whose single records collection reports the next width on every read."""
    vdb = AsyncMock()
    vdb.get_collection_info.side_effect = lambda name: VectorCollectionInfo(
        name=name, exists=True, dense_dimension=widths[0],
    )
    return vdb


async def test_cached_clients_follow_the_collection_width_after_a_rebuild(monkeypatch) -> None:
    """A rebuild changes the width but not the saved settings; clients cached before it must be rebuilt."""
    config = {"provider": "ollama", "isDefault": True, "configuration": {
        "model": "embeddinggemma", "dimensions": 512,
    }}
    widths = [768]
    vdb = _widths(widths)
    registry = _registry(vdb)
    requests: list[int] = []

    def build_model(provider, effective, *_args, **_kwargs) -> MagicMock:
        dimension = effective["configuration"].get("dimensions", 768)
        requests.append(dimension)
        model = MagicMock(model="embeddinggemma")
        model.aembed_query = AsyncMock(return_value=[0.1] * dimension)
        return model

    monkeypatch.setattr("app.utils.llm.get_embedding_model", build_model)
    monkeypatch.setattr("app.utils.llm.require_embeddings_placement", AsyncMock())

    from app.modules.retrieval import retrieval_service as retrieval_module
    from app.modules.transformers import vectorstore as index_module

    monkeypatch.setattr(index_module, "_model_window", AsyncMock(return_value=2048))
    monkeypatch.setattr(index_module, "load_ai_models", AsyncMock(return_value={"embedding": [config]}))
    monkeypatch.setattr(retrieval_module, "require_embeddings_placement", AsyncMock())
    monkeypatch.setattr(index_module, "require_embeddings_placement", AsyncMock())

    indexing = index_module.VectorStore.__new__(index_module.VectorStore)
    indexing.logger = MagicMock()
    indexing.collection_registry = registry
    indexing.config_service = make_config_service()
    indexing._ensure_sparse_embeddings = AsyncMock()
    indexing.dense_embeddings = None
    indexing._embedding_config_hash = None
    indexing._embedding_built_dimensions = None
    indexing._embedding_settings_dirty = True
    indexing._embedding_read_seq = 0
    indexing._embedding_change_events = 0
    indexing._embedding_published_seq = 0
    indexing._limits_applied_seq = 0
    indexing._embedding_checked_at = float("-inf")
    indexing._embedding_entry = None
    indexing.embedding_provider = None
    indexing._embedding_model_lock = asyncio.Lock()

    retrieval = retrieval_module.RetrievalService.__new__(retrieval_module.RetrievalService)
    retrieval.logger = MagicMock()
    retrieval.collection_registry = registry
    retrieval.config_service = AsyncMock()
    retrieval.config_service.get_config.return_value = {"embedding": [config]}
    retrieval._cached_dense_embeddings = None
    retrieval._cached_embedding_config_hash = None
    retrieval._cached_embedding_dimensions = None
    retrieval._embedding_model_lock = asyncio.Lock()

    await indexing.get_embedding_model_instance()
    first = await retrieval.get_embedding_model_instance()
    assert indexing.embedding_size == 768
    assert len(await first.aembed_query("q")) == 768

    # Unchanged width: both clients are reused.
    await indexing.get_embedding_model_instance()
    assert await retrieval.get_embedding_model_instance() is first
    assert requests == [768, 768]

    # An explicit rebuild (here: another process) moved the collections to the configured width.
    widths[0] = 512
    assert await retrieval.get_embedding_model_instance() is first  # the width is re-read after 30 seconds, not before
    monkeypatch.setattr("app.services.vector_db.collection_registry._RESOLVED_DIMENSION_TTL", 0)
    await indexing.get_embedding_model_instance()
    second = await retrieval.get_embedding_model_instance()
    assert second is not first
    assert indexing.embedding_size == 512
    assert len(await second.aembed_query("q")) == 512


async def test_rebuild_embeds_at_the_configured_width(monkeypatch) -> None:
    config = {"provider": "ollama", "isDefault": True, "configuration": {
        "model": "embeddinggemma", "dimensions": 512,
    }}
    registry = _registry(_widths([768]))

    def build_model(provider, effective, *_args, **_kwargs) -> MagicMock:
        dimension = effective["configuration"].get("dimensions", 768)
        model = MagicMock(model="embeddinggemma")
        model.aembed_query = AsyncMock(return_value=[0.1] * dimension)
        return model

    monkeypatch.setattr("app.utils.llm.get_embedding_model", build_model)
    monkeypatch.setattr("app.utils.llm.require_embeddings_placement", AsyncMock())
    from app.modules.transformers import vectorstore as module

    monkeypatch.setattr(module, "_model_window", AsyncMock(return_value=2048))
    monkeypatch.setattr(module, "load_ai_models", AsyncMock(return_value={"embedding": [config]}))
    store = module.VectorStore.__new__(module.VectorStore)
    store.logger = MagicMock()
    store.collection_registry = registry
    store.config_service = make_config_service()
    store._ensure_sparse_embeddings = AsyncMock()
    store._embedding_model_lock = asyncio.Lock()

    await store.get_embedding_model_instance(rebuild=True)
    assert store.embedding_size == 512  # not the 768 of the collections about to be dropped


CONFIG = {"provider": "ollama", "isDefault": True, "configuration": {"model": "embeddinggemma", "dimensions": 512}}


class _EntityIndex:
    """A vector DB holding one collection, whose width the stores' creates and drops change."""

    def __init__(self, width: int) -> None:
        self.width: int | None = width
        self.vdb = AsyncMock()
        self.vdb.get_capabilities = MagicMock(return_value=MagicMock(supports_sparse_vectors=False, spaces_per_org=False))
        self.vdb.get_collection_info.side_effect = lambda name: VectorCollectionInfo(
            name=name, exists=self.width is not None, dense_dimension=self.width,
        )
        self.vdb.delete_collection.side_effect = lambda _name: setattr(self, "width", None)
        self.vdb.create_collection.side_effect = lambda collection_name, config: setattr(self, "width", config.embedding_size)


def _entity_store(index: _EntityIndex, monkeypatch) -> tuple[Any, list[int]]:
    from app.modules.transformers import entity_vectorstore as module

    built: list[int] = []

    async def build(_cfg_service, effective, **_kwargs) -> MagicMock:
        built.append(effective["configuration"]["dimensions"])
        return MagicMock()

    pins = MagicMock()
    pins.return_value.epochs.begin_reset = AsyncMock()
    pins.return_value.epochs.confirm_reset = AsyncMock()
    pins.return_value.release_collection = AsyncMock()
    monkeypatch.setattr(module, "CollectionPinStore", pins)
    monkeypatch.setattr(module, "build_embeddings", build)
    monkeypatch.setattr(module, "require_embeddings_placement", AsyncMock())
    store = module.EntityVectorStore(
        logger=MagicMock(), config_service=make_config_service(), vector_db_service=index.vdb,
        collection_name="entities", recreate_on_dimension_mismatch=True,
    )
    store._read_embedding_config = AsyncMock(return_value=("saved-config", [CONFIG]))
    store._stored_config_hash = AsyncMock(return_value="saved-config")
    store._embedding_dimension = AsyncMock(side_effect=lambda: built[-1])
    store._ensure_payload_indexes = AsyncMock()
    store._model_of_a_stored_point = AsyncMock(return_value=None)
    store._holds_entities = AsyncMock(return_value=True)
    store._guard = MagicMock(return_value=MagicMock(replace_stale_for_writer=AsyncMock()))
    store._drop_collection = AsyncMock(side_effect=index.vdb.delete_collection)

    async def _run_under_lock(_name, action) -> object:
        return await action()

    store._under_recreate_lock = AsyncMock(side_effect=_run_under_lock)
    return store, built


async def test_entity_reset_moves_the_index_to_the_configured_width(monkeypatch) -> None:
    index = _EntityIndex(768)
    store, built = _entity_store(index, monkeypatch)

    await store._ensure_initialized()
    await store._ensure_initialized(recreate=True)
    assert built == [768]  # ordinary paths follow the width the index has, and keep the client
    assert index.width == 768

    assert await store.reset_collection()
    assert built == [768, 512]  # the rebuild moves it to the configured width, with the settings unchanged
    assert index.width == store._embedding_size == 512

    await store._ensure_initialized()
    await store._build_dense_embeddings(CONFIG)
    assert built == [768, 512, 512]  # and every other path follows it there


async def test_entity_reset_needs_readable_settings(monkeypatch) -> None:
    index = _EntityIndex(768)
    store, _ = _entity_store(index, monkeypatch)
    await store._ensure_initialized()
    store._read_embedding_config.return_value = None

    await store._ensure_initialized()  # an ordinary call keeps the client
    with pytest.raises(VectorStoreError):
        await store.reset_collection()
    index.vdb.delete_collection.assert_not_called()


@pytest.mark.parametrize("leader", [False, True], ids=["writer", "refill-leader"])
async def test_entity_clients_follow_a_reset_in_another_process(leader, monkeypatch) -> None:
    index = _EntityIndex(768)
    store, built = _entity_store(index, monkeypatch)
    await store._ensure_initialized()

    index.width = 512  # reset by another process; the saved settings did not change
    if not leader:
        monkeypatch.setattr("app.modules.transformers.entity_vectorstore._WIDTH_RECHECK_SECONDS", 0)
    await store._ensure_initialized(recreate=leader)
    assert built == [768, 512]
    assert store._embedding_size == 512
    assert index.width == 512
    index.vdb.delete_collection.assert_not_called()


async def test_refill_leader_does_not_drop_an_index_reset_while_it_initialises(monkeypatch) -> None:
    index = _EntityIndex(768)
    store, built = _entity_store(index, monkeypatch)

    async def probe() -> int:
        index.width = 512  # the reset lands after the client was built for 768
        return built[-1]

    store._embedding_dimension = AsyncMock(side_effect=probe)
    with pytest.raises(VectorStoreError):
        await store._ensure_initialized(recreate=True)
    index.vdb.delete_collection.assert_not_called()
    await store._ensure_initialized(recreate=True)
    assert built == [768, 512]


async def test_redis_reports_the_width_the_index_has_now() -> None:
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    redis = RedisVectorService.__new__(RedisVectorService)
    redis._assert_connected = lambda: None
    redis._index_name = lambda name: name
    redis._collection_configs = {"records": CollectionConfig(embedding_size=768)}  # created here, recreated elsewhere
    redis.client = MagicMock()
    attribute = [b"identifier", b"dense_embedding", b"type", b"VECTOR", b"dim", b"512"]
    redis.client.execute_command = AsyncMock(return_value=[b"num_docs", b"3", b"attributes", [attribute]])
    assert (await redis.get_collection_info("records")).dense_dimension == 512

    redis.client.execute_command.return_value = [b"num_docs", b"3"]  # a reply that does not say
    assert (await redis.get_collection_info("records")).dense_dimension == 768


async def test_a_repeated_query_is_embedded_again_after_the_width_changed(monkeypatch) -> None:
    from app.modules.retrieval import retrieval_service as module
    from app.modules.retrieval.query_embedding_cache import QueryEmbeddingCache

    monkeypatch.setattr(module, "instruct_query", lambda _model, query: query)
    monkeypatch.setattr(module, "reporting_throttles", lambda _model, call: call)
    service = module.RetrievalService.__new__(module.RetrievalService)
    service.logger = MagicMock()
    service._query_embeddings = QueryEmbeddingCache(ttl_seconds=600, max_entries=8)
    service._cached_embedding_config_hash = "saved-config"
    service._capabilities = MagicMock(supports_sparse_vectors=False)
    service._query_embedding_model = MagicMock(return_value=None)
    service._query_embed_bounds = MagicMock(return_value=(5, 5))
    service._ensure_sparse_embedder = AsyncMock(return_value=None)
    service._run_searches = AsyncMock(return_value=[])

    async def search(width: int) -> int:
        model = MagicMock()
        model.aembed_query = AsyncMock(return_value=[0.1] * width)
        service._cached_embedding_dimensions = width
        service.get_embedding_model_instance = AsyncMock(return_value=model)
        await service._execute_parallel_searches(queries=["q"], filter=None, limit=5, org_id="org", user_id="user")
        assert len(service._run_searches.await_args.args[5][0]) == width
        return model.aembed_query.await_count

    assert await search(768) == 1
    assert await search(768) == 0  # same width: the kept vector is reused
    assert await search(512) == 1
