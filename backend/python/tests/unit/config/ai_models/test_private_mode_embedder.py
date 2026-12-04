"""A new install set up in a Private mode is offered bge-m3 by the built-in embedding service; cloud and existing
installs keep bge-large-en-v1.5."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.config.ai_models.providers.embedding_only as embedding_only
from app.config.constants.ai_models import (
    DEFAULT_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_MODEL,
)
from tests.support.fresh_module import fresh_copy


@pytest.mark.parametrize(
    ("floor", "offered"),
    [(None, DEFAULT_EMBEDDING_MODEL), ("", DEFAULT_EMBEDDING_MODEL), ("cloud", DEFAULT_EMBEDDING_MODEL),
     ("cpu", PRIVATE_MODE_EMBEDDING_MODEL), ("gpu_small", PRIVATE_MODE_EMBEDDING_MODEL),
     ("gpu_large", PRIVATE_MODE_EMBEDDING_MODEL)],
)
def test_the_builtin_provider_offers_bge_m3_only_on_a_private_install(floor, offered, monkeypatch) -> None:
    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    module = fresh_copy(embedding_only)
    assert module.DefaultEmbeddingProvider._provider_metadata["modelName"] == offered


def test_the_cloud_offer_is_todays_model() -> None:
    assert DEFAULT_EMBEDDING_MODEL == "BAAI/bge-large-en-v1.5"


@pytest.mark.parametrize("model", [DEFAULT_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_MODEL])
def test_a_saved_builtin_entry_embeds_with_the_model_it_names(model) -> None:
    from app.utils.aimodels import _get_embedding_model_impl

    with patch("app.utils.aimodels.get_embedding_server_embeddings", side_effect=lambda name: name):
        got = _get_embedding_model_impl("default", {"configuration": {"model": model}, "isDefault": True})
    assert got == model


async def test_the_embedding_server_warms_the_model_the_saved_entry_names() -> None:
    from app.embedding_main import _saved_builtin_model

    config = MagicMock()
    config.get_config = AsyncMock(return_value={"embedding": [
        {"provider": "default", "isDefault": True, "configuration": {"model": PRIVATE_MODE_EMBEDDING_MODEL}},
    ]})
    assert await _saved_builtin_model(config) == PRIVATE_MODE_EMBEDDING_MODEL
    config.get_config = AsyncMock(return_value={"embedding": [{"provider": "openAI", "configuration": {"model": "x"}}]})
    assert await _saved_builtin_model(config) is None
    config.get_config = AsyncMock(side_effect=RuntimeError("down"))
    assert await _saved_builtin_model(config) is None
