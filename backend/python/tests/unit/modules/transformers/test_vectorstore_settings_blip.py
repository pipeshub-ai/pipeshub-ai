"""IX1 QA r2 probe: one failed read of the AI-model settings must not pin the fallback embedding model.

`load_ai_models(raise_on_error=False)` answers {} when the store cannot be read, which builds the local fallback model.
Base and round 1 read again on the next record. Round 2 marks the settings clean before the read and does not look again
until a change event or the 300 s safety net, so a single blip keeps every record on the fallback for up to 5 minutes.
Reuses the author's `world` fixture.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from tests.unit.modules.transformers.test_vectorstore_embed_setup import world  # noqa: F401


@pytest.mark.asyncio
async def test_one_failed_settings_read_does_not_pin_the_fallback_model(world) -> None:  # noqa: F811
    vector_store, config, store, state, builds, key = world
    await vector_store.get_embedding_model_instance()  # the configured model
    assert builds[-1]["configuration"]["model"] == "text-embedding-3-small"
    # an admin change arrives (event) while the store is briefly unreadable for the next read
    good = store.get_key.side_effect
    store.get_key = AsyncMock(side_effect=ConnectionError("blip"))
    config._invalidation_callback(key)
    await vector_store.get_embedding_model_instance()
    fell_back = builds[-1] is None
    # the store is back; no further event
    store.get_key = AsyncMock(side_effect=good)
    for _ in range(3):
        await vector_store.get_embedding_model_instance()
    print("after blip: fallback built =", fell_back, "; last build =", builds[-1])
    assert builds[-1] is not None and builds[-1]["configuration"]["model"] == "text-embedding-3-small", (
        "the record after the store came back still embeds with the fallback model"
    )
