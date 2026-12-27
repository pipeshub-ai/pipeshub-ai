"""A saved Ollama dimension must not resize an existing embedding space."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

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
    registry._resolved_dimension = None  # the short memo has run out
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


async def test_entity_reset_moves_the_index_to_the_configured_width(monkeypatch) -> None:
    config = {"provider": "ollama", "isDefault": True, "configuration": {
        "model": "embeddinggemma", "dimensions": 512,
    }}
    from app.modules.transformers import entity_vectorstore as module

    built: list[int] = []

    async def build(_cfg_service, effective, **_kwargs) -> MagicMock:
        built.append(effective["configuration"]["dimensions"])
        return MagicMock()

    monkeypatch.setattr(module, "build_embeddings", build)
    monkeypatch.setattr(module, "require_embeddings_placement", AsyncMock())
    store = module.EntityVectorStore(
        logger=MagicMock(), config_service=make_config_service(), vector_db_service=_widths([768]),
        collection_name="entities",
    )
    store._capabilities = MagicMock(supports_sparse_vectors=False)
    store._read_embedding_config = AsyncMock(return_value=("saved-config", [config]))
    store._embedding_dimension = AsyncMock(side_effect=lambda: built[-1])
    store._init_collection = AsyncMock()
    store._under_recreate_lock = AsyncMock()

    await store._ensure_initialized()
    await store._ensure_initialized(recreate=True)
    assert built == [768]  # ordinary paths follow the width the index has, and keep the client

    assert await store.reset_collection()
    assert built == [768, 512]  # the rebuild moves it to the configured width, with the settings unchanged
    assert store._embedding_size == 512

    await store._build_dense_embeddings(config)
    assert built == [768, 512, 768]  # and only the rebuild does
