"""A settings change whose replacement client cannot be built is retried by the next record, not served the old client for 300 s."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.modules.transformers import vectorstore as vs
from tests.unit.modules.transformers.test_vectorstore_embed_setup import (  # noqa: F401  (world is a fixture)
    _models,
    world,
)


@pytest.mark.asyncio
async def test_a_failed_replacement_stays_dirty_and_is_retried(world) -> None:  # noqa: F811
    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    config_hash_of_old = vector_store._embedding_config_hash
    state["models"] = _models("text-embedding-3-large")
    config._invalidation_callback(key)
    gateway = vs.get_embedding_gateway()
    gateway.probe_dimension = AsyncMock(side_effect=ConnectionError("probe failed"))
    with pytest.raises(Exception):  # noqa: B017  (wrapped by the embedding-model error)
        await vector_store.get_embedding_model_instance()
    attempts = len(builds)
    gateway.probe_dimension = AsyncMock(return_value=2)
    await vector_store.get_embedding_model_instance()  # no event: it was left dirty
    assert len(builds) == attempts + 1, "the next record built the replacement again"
    assert vector_store._embedding_config_hash != config_hash_of_old

