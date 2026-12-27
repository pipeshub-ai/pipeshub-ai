"""A VectorStore built from an embedding config that carries ``rateLimit`` must put that limit in the
process's registry, so the indexing path admits: the limits are applied when the settings are read, not only when a client is built."""

from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from app.config.constants.service import config_node_constants
from app.modules.transformers import embed_admission
from app.modules.transformers import vectorstore as vsmod
from app.services.llm_gateway import embed_rate, rate_bucket
from app.services.llm_gateway.rate_bucket import limits_registry
from tests.support.eventually import until
from tests.support.settle import settle


@pytest.fixture(autouse=True)
async def _clean_limits() -> Any:  # noqa: ANN401
    """The registry, the refreshers, the periodic re-read task and the home loop are process-wide: put back what the test found."""
    registry = limits_registry()
    limits, refreshers = dict(registry._limits), dict(registry._refreshers)
    home, mine = rate_bucket._home, dict(embed_rate._REFRESHERS)
    try:
        yield
    finally:
        await embed_rate.stop_periodic_limits_refresh()
        embed_rate._REFRESHERS.clear()
        embed_rate._REFRESHERS.update(mine)
        registry._limits.clear()
        registry._limits.update(limits)
        registry._refreshers.clear()
        registry._refreshers.update(refreshers)
        rate_bucket.set_home_loop(home)


async def _dim() -> int:
    return 8


async def _noop() -> None:
    return None


class _Config:
    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return default


class _Vectors:
    def get_capabilities(self) -> Any:  # noqa: ANN401
        from app.services.vector_db.qdrant.qdrant import _QDRANT_CAPABILITIES

        return _QDRANT_CAPABILITIES


async def test_a_store_built_from_a_limited_config_admits(monkeypatch) -> None:
    async def probe(*_a: Any, **_k: Any) -> list[float]:  # noqa: ANN401
        return [0.0] * 8

    vs = vsmod.VectorStore(logging.getLogger("qa"), _Config(), SimpleNamespace(), SimpleNamespace(strategy=None,
                           manifest_store=None, list_managed_collections=None), _Vectors())
    config = {"provider": "openAI", "isDefault": True, "configuration": {
        "model": "text-embedding-3-small", "apiKey": "sk-not-a-key", "endpoint": "http://203.0.113.9/v1",
        "rateLimit": {"requestsPerMinute": 3000, "tokensPerMinute": 1000000}}}
    monkeypatch.setattr(vsmod, "get_embedding_gateway", lambda: SimpleNamespace(probe_dimension=lambda _e: _dim()))
    monkeypatch.setattr(vs, "_ensure_sparse_embeddings", _noop)
    async def load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"embedding": [config]}

    async def placement(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    monkeypatch.setattr(vsmod, "load_ai_models", load)
    monkeypatch.setattr(vsmod, "require_embeddings_placement", placement, raising=False)  # absent where the placement pin is
    await vs.get_embedding_model_instance()
    adapter = embed_admission._rate_module().embed_limiter_of(vs.dense_embeddings)
    assert adapter is not None, "the client carries no rate adapter"
    assert limits_registry().get(adapter.key) is not None, "the configured rateLimit never reached the limits registry"
    assert embed_admission.limiter_for(vs.dense_embeddings) is not None


async def test_a_limit_added_to_an_unchanged_model_is_applied_without_a_new_client(monkeypatch) -> None:
    """The settings hash does not include the limit: a later read that carries one must still reach the registry."""
    vs = vsmod.VectorStore(logging.getLogger("qa"), _Config(), SimpleNamespace(), SimpleNamespace(strategy=None,
                           manifest_store=None, list_managed_collections=None), _Vectors())
    base = {"provider": "openAI", "isDefault": True, "configuration": {
        "model": "text-embedding-3-small", "apiKey": "sk-not-a-key", "endpoint": "http://203.0.113.9/v1"}}
    limited = {**base, "configuration": {**base["configuration"], "rateLimit": {"tokensPerMinute": 500000}}}
    current = [base]

    async def load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"embedding": [current[0]]}

    async def placement(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    monkeypatch.setattr(vsmod, "get_embedding_gateway", lambda: SimpleNamespace(probe_dimension=lambda _e: _dim()))
    monkeypatch.setattr(vs, "_ensure_sparse_embeddings", _noop)
    monkeypatch.setattr(vsmod, "load_ai_models", load)
    monkeypatch.setattr(vsmod, "require_embeddings_placement", placement, raising=False)  # absent where the placement pin is
    await vs.get_embedding_model_instance()
    adapter = embed_admission._rate_module().embed_limiter_of(vs.dense_embeddings)
    assert adapter is not None and limits_registry().get(adapter.key) is None
    current[0] = limited
    vs._embedding_settings_dirty = True
    await vs.get_embedding_model_instance()
    assert limits_registry().get(adapter.key) is not None


async def test_a_lowered_limit_applies_on_the_change_event_without_a_record(monkeypatch) -> None:
    rate_bucket.set_home_loop(asyncio.get_running_loop())
    vs = vsmod.VectorStore(logging.getLogger("t"), _Config(), SimpleNamespace(), SimpleNamespace(strategy=None,
                           manifest_store=None, list_managed_collections=None), _Vectors())
    cfg = {"model": "text-embedding-3-small", "apiKey": "sk-not-a-key", "endpoint": "http://203.0.113.9/v1"}
    current = [{"provider": "openAI", "isDefault": True, "configuration": {**cfg, "rateLimit": {"tokensPerMinute": 1_000_000}}}]

    async def load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"embedding": [current[0]]}

    async def placement(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    import app.utils.llm as llm

    monkeypatch.setattr(vsmod, "get_embedding_gateway", lambda: SimpleNamespace(probe_dimension=lambda _e: _dim()))
    monkeypatch.setattr(vs, "_ensure_sparse_embeddings", _noop)
    monkeypatch.setattr(vsmod, "load_ai_models", load)
    monkeypatch.setattr(llm, "load_ai_models", load)
    monkeypatch.setattr(vsmod, "require_embeddings_placement", placement, raising=False)
    await vs.get_embedding_model_instance()
    adapter = embed_admission._rate_module().embed_limiter_of(vs.dense_embeddings)
    assert limits_registry().get(adapter.key).tpm == 1_000_000
    current[0] = {"provider": "openAI", "isDefault": True, "configuration": {**cfg, "rateLimit": {"tokensPerMinute": 200_000}}}
    t = threading.Thread(target=vs._on_config_change, args=(config_node_constants.AI_MODELS.value,))
    t.start()
    t.join()
    assert await until(lambda: limits_registry().get(adapter.key).tpm == 200_000), "the change event did not apply the lowered limit"


async def test_a_limit_makes_a_self_hosted_endpoint_remote_and_removing_it_makes_it_local_again(monkeypatch) -> None:
    """A self-hosted OpenAI-protocol server on a private address is not paid for and not paced; with a rateLimit it is both.
    The settings hash does not change, so the classification is compared on its own and the client is rebuilt on a flip."""
    vs = vsmod.VectorStore(logging.getLogger("t"), _Config(), SimpleNamespace(), SimpleNamespace(strategy=None,
                           manifest_store=None, list_managed_collections=None), _Vectors())
    base = {"provider": "openAICompatible", "isDefault": True, "configuration": {
        "model": "local-model", "apiKey": "sk-not-a-key", "endpoint": "http://10.0.0.5:8000/v1"}}
    limited = {**base, "configuration": {**base["configuration"], "rateLimit": {"tokensPerMinute": 300000}}}
    current = [base]

    async def load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"embedding": [current[0]]}

    async def placement(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    built: list[bool] = []
    real_build = vs._build_embedding_model

    async def build(configs: Any, config_hash: str) -> bool:  # noqa: ANN401
        built.append(True)
        return await real_build(configs, config_hash)

    monkeypatch.setattr(vsmod, "get_embedding_gateway", lambda: SimpleNamespace(probe_dimension=lambda _e: _dim()))
    monkeypatch.setattr(vs, "_ensure_sparse_embeddings", _noop)
    monkeypatch.setattr(vs, "_build_embedding_model", build)

    async def query(self: Any, *_a: Any, **_k: Any) -> list[float]:  # noqa: ANN401
        return [0.0] * 8

    from langchain_openai import OpenAIEmbeddings

    monkeypatch.setattr(OpenAIEmbeddings, "aembed_query", query)  # the local path measures the vector size with one query
    monkeypatch.setattr(vsmod, "load_ai_models", load)
    monkeypatch.setattr(vsmod, "require_embeddings_placement", placement, raising=False)
    await vs.get_embedding_model_instance()
    assert embed_admission.limiter_for(vs.dense_embeddings) is None and vs._is_local_cpu_embedding()
    current[0] = limited
    vs._embedding_settings_dirty = True
    await vs.get_embedding_model_instance()
    assert len(built) == 2, "the client was not rebuilt when the limit made the endpoint remote"
    assert embed_admission.limiter_for(vs.dense_embeddings) is not None and not vs._is_local_cpu_embedding()
    current[0] = base
    vs._embedding_settings_dirty = True
    await vs.get_embedding_model_instance()
    assert len(built) == 3 and embed_admission.limiter_for(vs.dense_embeddings) is None


async def test_an_older_settings_read_does_not_put_its_limits_over_a_newer_one(monkeypatch) -> None:
    """Two reads overlap: the older one finishes loading while the newer one is still building its client, so the newer read has
    not published yet. The registry keeps the newer limit. Mutation: every read writes its limits, and the older one restores 1M."""
    vs = vsmod.VectorStore(logging.getLogger("t"), _Config(), SimpleNamespace(), SimpleNamespace(strategy=None,
                           manifest_store=None, list_managed_collections=None), _Vectors())
    base = {"model": "text-embedding-3-small", "apiKey": "sk-not-a-key", "endpoint": "http://203.0.113.9/v1"}
    old = {"provider": "openAI", "isDefault": True, "configuration": {**base, "rateLimit": {"tokensPerMinute": 1_000_000}}}
    new = {"provider": "openAI", "isDefault": True, "configuration": {**base, "rateLimit": {"tokensPerMinute": 200_000}}}
    key = embed_rate._key_of_entry(old)
    loads: list[int] = []
    older_may_finish, building, may_build = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        loads.append(1)
        if len(loads) == 1:
            await older_may_finish.wait()  # the first read is slow
            return {"embedding": [old]}
        return {"embedding": [new]}

    async def build(_configs: Any, _hash: str) -> bool:  # noqa: ANN401
        building.set()
        await may_build.wait()
        return False

    async def placement(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    monkeypatch.setattr(vsmod, "load_ai_models", load)
    monkeypatch.setattr(vsmod, "require_embeddings_placement", placement, raising=False)
    monkeypatch.setattr(vs, "_build_embedding_model", build)
    older = asyncio.create_task(vs._refresh_embedding_settings(0))
    assert await until(lambda: len(loads) == 1)
    newer = asyncio.create_task(vs._refresh_embedding_settings(0))
    assert await until(building.is_set)  # the newer read applied its limits and is building: nothing is published yet
    assert limits_registry().get(key).tpm == 200_000
    older_may_finish.set()
    may_build.set()
    await settle(asyncio.gather(older, newer))
    assert limits_registry().get(key).tpm == 200_000
