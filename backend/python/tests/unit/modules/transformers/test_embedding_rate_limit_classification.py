"""A private endpoint with a configured rate limit is a rate-limited provider for every consumer, not only the client factory:
indexing keeps the gateway (the 429 policy), the dimension probe pays like any embedding call, and retrieval does not treat the
client as local."""

from __future__ import annotations

from typing import Any

import pytest

from app.utils.aimodels import is_local_cpu_embedding_provider, rate_limit_of
from tests.support.embed_rate_state import (
    isolated_embed_rate_state,  # noqa: F401 - fixture
)
from tests.support.vectorstore_world import make_vectorstore

PRIVATE = "http://10.0.0.5:4000/v1"


@pytest.fixture(autouse=True)
def _embed_rate_state(isolated_embed_rate_state: None) -> None:  # noqa: F811 - a fixture argument
    """The install secret, its bound flag, the registry and the refreshers are put back after each test."""



def _configuration(rate_limit: dict[str, Any] | None) -> dict[str, Any]:
    c: dict[str, Any] = {"endpoint": PRIVATE, "model": "m"}
    if rate_limit is not None:
        c["rateLimit"] = rate_limit
    return c


@pytest.mark.parametrize(("limit", "local"), [(None, True), ({"requestsPerMinute": 60}, False)])
def test_the_vector_store_classifies_the_active_client_with_its_configured_limit(limit: dict[str, Any] | None, local: bool) -> None:
    vs = make_vectorstore()
    vs.embedding_provider = "litellmProxy"
    vs.embedding_endpoint = PRIVATE
    vs._embedding_entry = {"provider": "litellmProxy", "configuration": _configuration(limit)}  # the entry the limits are applied to
    assert vs._is_local_cpu_embedding() is local


def test_the_classifier_agrees_for_the_same_configuration_everywhere() -> None:
    limited, free = _configuration({"requestsPerMinute": 60}), _configuration(None)
    assert not is_local_cpu_embedding_provider("litellmProxy", PRIVATE, rate_limit_of(limited))
    assert is_local_cpu_embedding_provider("litellmProxy", PRIVATE, rate_limit_of(free))



def _entries(rate_limit: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [{"provider": "litellmProxy", "isDefault": True, "configuration": {**_configuration(rate_limit), "apiKey": "k"}}]


def test_a_client_cached_before_a_limit_was_set_is_built_again() -> None:
    from app.utils.aimodels import embedding_client_key, embedding_config_hash

    assert embedding_client_key(_entries(None)) != embedding_client_key(_entries({"requestsPerMinute": 60}))
    # a limit's value is applied without a rebuild, and an entry with no limit keeps the hash it always had
    assert embedding_client_key(_entries({"requestsPerMinute": 60})) == embedding_client_key(_entries({"requestsPerMinute": 120}))
    assert embedding_client_key(_entries(None)) == embedding_config_hash(_entries(None))
    assert embedding_client_key(None) == embedding_config_hash(None)


async def test_the_retrieval_service_builds_its_client_again_when_a_limit_is_first_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.retrieval import retrieval_service as mod

    ai_models: dict[str, Any] = {"embedding": _entries(None)}
    service = mod.RetrievalService.__new__(mod.RetrievalService)
    service.logger = MagicMock()
    service._cached_dense_embeddings = None
    service._cached_embedding_config_hash = None
    service._cached_embedding_is_local = True
    import asyncio

    service._embedding_model_lock = asyncio.Lock()
    service.config_service = MagicMock()
    service.config_service.get_config = AsyncMock(side_effect=lambda *_a, **_k: ai_models)
    built: list[object] = []

    async def build(_cs: object, config: dict[str, Any] | None, sdk_retries: int | None = None) -> object:
        built.append(object())
        return built[-1]

    monkeypatch.setattr(mod, "build_embeddings", build)
    monkeypatch.setattr(mod, "require_embeddings_placement", AsyncMock())
    first = await service.get_embedding_model_instance()
    assert await service.get_embedding_model_instance() is first and len(built) == 1  # reused while nothing changed
    assert service._cached_embedding_is_local is True
    ai_models["embedding"] = _entries({"requestsPerMinute": 60})
    second = await service.get_embedding_model_instance()
    assert second is not first and len(built) == 2
    assert service._cached_embedding_is_local is False


def test_a_client_cached_before_the_gpu_switch_was_changed_is_built_again() -> None:
    from app.utils.aimodels import embedding_client_key

    def key(rate_limit: dict[str, Any] | None, **configuration: bool) -> str:
        [entry] = _entries(rate_limit)
        return embedding_client_key([{**entry, "configuration": {**entry["configuration"], **configuration}}])

    assert key(None, servedOnGpu=True) != key(None)
    assert key(None, servedOnGpu=False) == key(None)  # off is as before the switch existed: nothing is rebuilt
    limit = {"requestsPerMinute": 60}
    assert key(limit, servedOnGpu=True) != key(limit)
