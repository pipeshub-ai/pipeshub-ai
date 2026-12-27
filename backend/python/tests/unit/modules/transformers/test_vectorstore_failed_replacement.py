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



@pytest.mark.asyncio
async def test_a_superseded_settings_read_does_not_replace_a_newer_client(world) -> None:  # noqa: F811
    import asyncio

    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    release = asyncio.Event()
    good = store.get_key.side_effect

    async def slow_read_of_a(k, **_):  # noqa: ANN202
        await release.wait()  # R1's answer is delayed, and it carries the old settings
        return _models("text-embedding-3-small")

    store.get_key = AsyncMock(side_effect=slow_read_of_a)
    config._invalidation_callback(key)
    r1 = asyncio.ensure_future(vector_store.get_embedding_model_instance())
    await asyncio.sleep(0)
    state["models"] = _models("text-embedding-3-large")
    store.get_key = AsyncMock(side_effect=good)
    config._invalidation_callback(key)
    await vector_store.get_embedding_model_instance()  # R2 reads B and builds it
    models_after_r2 = [b["configuration"]["model"] for b in builds]
    release.set()
    await r1
    assert [b["configuration"]["model"] for b in builds] == models_after_r2, "R1 rebuilt the superseded settings"
    assert builds[-1]["configuration"]["model"] == "text-embedding-3-large"


@pytest.mark.asyncio
async def test_a_record_arriving_during_a_pending_refresh_does_not_take_the_stale_client(world) -> None:  # noqa: F811
    import asyncio

    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()
    state["models"] = _models("text-embedding-3-large")
    gate = asyncio.Event()
    good = store.get_key.side_effect
    reads: list[str] = []

    async def read(k, **_):  # noqa: ANN202
        reads.append(k)
        await gate.wait()
        return await good(k)

    store.get_key = AsyncMock(side_effect=read)
    config._invalidation_callback(key)
    r1 = asyncio.ensure_future(vector_store.get_embedding_model_instance())
    await asyncio.sleep(0)
    r2 = asyncio.ensure_future(vector_store.get_embedding_model_instance())
    await asyncio.sleep(0)
    assert not r2.done(), "the second record returned the old client while the settings read was pending"
    assert len(reads) == 2, "the second record looks at the settings too"
    gate.set()
    await asyncio.gather(r1, r2)
    assert builds[-1]["configuration"]["model"] == "text-embedding-3-large"
