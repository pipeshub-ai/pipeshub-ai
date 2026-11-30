"""``embed.setup`` is paid once per config, not once per record.

Every record read the AI-model settings from the key-value store (decrypted, over the network) before it
could embed anything: ~2 s of a 13 s slot hold on a loaded stack. The read now goes through the
configuration service's cache, which every writer invalidates, bounded by a maximum age in case the
invalidation subscription died.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.transformers import vectorstore as vs
from app.modules.transformers.vectorstore import VectorStore
from tests.support.vector_db import make_collection_registry
from tests.unit.config.test_configuration_service import _build_service

AI_KEY = "/services/aiModels"


def _models(model: str = "text-embedding-3-small") -> dict:
    return {"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": model, "apiKey": "k"}}]}


class _Embedder:
    model_name = "m"

    async def aembed_query(self, text: str) -> list[float]:
        return [0.0, 1.0]


@pytest.fixture
def world():  # noqa: ANN201
    from app.config.constants.service import config_node_constants

    key = config_node_constants.AI_MODELS.value
    store = AsyncMock()
    state = {"models": _models()}

    async def get_key(k, **_):  # noqa: ANN202
        return state["models"] if k == key else None

    store.get_key = AsyncMock(side_effect=get_key)
    config = _build_service(store)
    vdb = MagicMock()
    vdb.get_capabilities = MagicMock(return_value=MagicMock(supports_sparse_vectors=False))
    vector_store = VectorStore(
        logger=logging.getLogger("t"), config_service=config, graph_provider=AsyncMock(),
        collection_registry=make_collection_registry(), vector_db_service=vdb,
    )
    gateway = MagicMock()
    gateway.probe_dimension = AsyncMock(return_value=2)
    builds = []

    async def build(_config_service, cfg, sdk_retries=None):  # noqa: ANN202
        builds.append(cfg)
        return _Embedder()

    with patch.object(vs, "build_embeddings", build), patch.object(vs, "get_embedding_gateway", return_value=gateway), \
            patch.object(vs, "_model_window", AsyncMock(return_value=None)), \
            patch.object(vs, "require_embeddings_placement", AsyncMock()):
        yield vector_store, config, store, state, builds, key


@pytest.mark.asyncio
async def test_the_settings_are_read_from_the_store_once_for_many_records(world) -> None:
    vector_store, config, store, _state, builds, key = world
    spy = AsyncMock(wraps=config.get_config)
    config.get_config = spy
    for _ in range(20):
        await vector_store.get_embedding_model_instance()
    reads = [c for c in store.get_key.await_args_list if c.args[0] == key]
    assert len(reads) == 1
    assert len(builds) == 1
    assert spy.await_count == 1, "no record after the first asks the configuration service at all"


@pytest.mark.asyncio
async def test_a_change_is_picked_up_on_the_change_event(world) -> None:
    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    state["models"] = _models("text-embedding-3-large")
    await vector_store.get_embedding_model_instance()
    assert len(builds) == 1, "nothing told the store about the change yet"
    config._invalidation_callback(key)  # what every writer publishes, delivered by the change subscription
    await vector_store.get_embedding_model_instance()
    assert [b["configuration"]["model"] for b in builds] == ["text-embedding-3-small", "text-embedding-3-large"]


@pytest.mark.asyncio
async def test_a_change_of_another_setting_does_not_cause_a_read(world) -> None:
    vector_store, config, store, _state, builds, key = world
    await vector_store.get_embedding_model_instance()
    config._invalidation_callback("/services/somethingElse")
    await vector_store.get_embedding_model_instance()
    assert len([c for c in store.get_key.await_args_list if c.args[0] == key]) == 1


@pytest.mark.asyncio
async def test_a_clear_all_event_makes_the_next_record_look_again(world) -> None:
    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    state["models"] = _models("text-embedding-3-large")
    config._invalidation_callback("__CLEAR_ALL__")
    await vector_store.get_embedding_model_instance()
    assert len(builds) == 2


@pytest.mark.asyncio
async def test_the_safety_net_finds_a_change_whose_event_never_came(world) -> None:
    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    state["models"] = _models("text-embedding-3-large")
    vector_store._embedding_checked_at -= vs.EMBED_CONFIG_MAX_AGE_SECONDS + 1  # the subscription is down: no event
    await vector_store.get_embedding_model_instance()
    assert len(builds) == 2


@pytest.mark.asyncio
async def test_the_placement_pin_is_still_asked_for_every_record(world) -> None:
    vector_store, *_ = world
    for _ in range(3):
        await vector_store.get_embedding_model_instance()
    # the first record builds the client (which checks it); each later one asks again
    assert vs.require_embeddings_placement.await_count == 2


@pytest.mark.asyncio
async def test_a_settings_store_that_cannot_be_read_is_not_taken_for_unchanged(world) -> None:
    vector_store, config, store, state, builds, key = world
    good = store.get_key.side_effect
    store.get_key = AsyncMock(side_effect=ConnectionError("down"))
    with pytest.raises(ConnectionError):  # no client yet: the record is retried, not embedded with the default model
        await vector_store.get_embedding_model_instance()
    assert builds == []
    store.get_key = AsyncMock(side_effect=good)
    await vector_store.get_embedding_model_instance()  # no change event needed: the settings were left dirty
    assert builds[-1]["configuration"]["model"] == "text-embedding-3-small"
