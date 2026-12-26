"""The embedder the prefetch, the embedding server's warm-up and search name agrees with the model the app really builds
(RetrievalService.get_embedding_model_instance -> build_embeddings -> the embedding-server client), over random settings
worlds: padded names, legacy comma lists, missing models, hosted and local providers."""
import asyncio
import random
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.ai_mode import prefetch
from app.config.constants.ai_models import (
    DEFAULT_EMBEDDING_MODEL,
    LOCAL_EMBEDDING_PROVIDERS,
    PRIVATE_MODE_EMBEDDING_MODEL,
    embedder_in_use,
)
from app.modules.retrieval.retrieval_service import RetrievalService
from tests.support.embed_rate_state import isolated_embed_rate_state  # noqa: F401 - fixture

SEED = 20261208  # the seed the worlds were first drawn with; rotate when the case list changes
PROVIDERS = ["default", "huggingFace", "sentenceTransformers", "openAI", "ollama", "openAICompatible"]
MODELS = [None, "", "BAAI/bge-m3", "org/st-small", "BAAI/bge-large-en-v1.5", " BAAI/bge-m3 ", "org/a,org/b"]


def world(rng: random.Random) -> object:
    shape = rng.random()
    if shape < 0.08:
        return None
    if shape < 0.14:
        return {}
    if shape < 0.2:
        return {"embedding": []}
    entries = []
    for _ in range(rng.randint(1, 3)):
        cfg = {"provider": rng.choice(PROVIDERS), "configuration": {}}
        model = rng.choice(MODELS)
        if model is not None:
            cfg["configuration"]["model"] = model
        if cfg["provider"] not in ("default", "huggingFace", "sentenceTransformers"):
            cfg["configuration"].update(apiKey="k", endpoint="http://10.0.0.5:8000/v1")
        if rng.random() < 0.4:
            cfg["isDefault"] = True
        entries.append(cfg)
    return {"embedding": entries}


class Store:
    def __init__(self, settings: object) -> None:
        self.settings = settings

    async def get_config(self, *_a, **_k) -> object:
        return self.settings


def app_builds(settings: object) -> tuple[str, str] | None:
    """(provider, model) of the embedding-server client the app really builds, or None (hosted, or it fails)."""
    built: list[str] = []

    def fake_server(model_name: str | None = None, **_k: object) -> SimpleNamespace:
        built.append(model_name)
        return SimpleNamespace(model=model_name)

    async def run() -> object:
        fake = SimpleNamespace(config_service=Store(settings), _cached_dense_embeddings=None, _cached_embedding_config_hash=None,
                               _embedding_model_lock=asyncio.Lock(), _cached_embedding_is_local=None,
                               logger=SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None, debug=lambda *a, **k: None))
        return await RetrievalService.get_embedding_model_instance(fake)

    async def no_pin(*_a, **_k) -> None:
        return None

    async def passthrough(_c: object, model: object) -> object:
        return model

    with patch("app.utils.aimodels.get_embedding_server_embeddings", fake_server), \
            patch("app.utils.llm.require_embeddings_placement", no_pin), patch("app.utils.llm._guarded", passthrough), \
            patch("app.utils.aimodels._decorate_embeddings", lambda e, *a, **k: e), \
            patch("app.modules.retrieval.retrieval_service.require_embeddings_placement", no_pin, create=True):
        try:
            result = asyncio.run(run())
        except Exception:
            return None
    if result is None or not built:
        return None
    entries = (settings or {}).get("embedding") if isinstance(settings, dict) else None
    provider = "default"
    if entries:
        provider = next((c for c in entries if c.get("isDefault", False)), entries[0])["provider"]
    return provider, built[0]


@pytest.mark.parametrize("n", range(300))
def test_the_prefetch_covers_what_the_app_builds(n: int, isolated_embed_rate_state: None) -> None:  # noqa: F811 - a fixture argument
    rng = random.Random(SEED * 1000 + n)
    settings = world(rng)
    real = app_builds(settings)
    with patch.object(prefetch, "_saved_settings", lambda: settings):
        covered = prefetch.embedder()
    if real is None:
        return  # hosted or the app cannot build it: nothing to fetch for it
    assert real[0] in LOCAL_EMBEDDING_PROVIDERS
    assert covered == real[1], f"settings={settings!r}: app builds {real!r}, prefetch covers {covered!r}"
    assert embedder_in_use(settings) == real


@pytest.mark.parametrize(("floor", "fallback"), [(None, DEFAULT_EMBEDDING_MODEL), ("cpu", PRIVATE_MODE_EMBEDDING_MODEL)])
def test_unreadable_settings_mean_the_fallback_unless_an_existing_install_is_declared(
    monkeypatch, floor: str | None, fallback: str
) -> None:
    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)

    def boom() -> object:
        raise TimeoutError
    with patch.object(prefetch, "_saved_settings", boom):
        monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "false")
        with pytest.raises(prefetch.UnresolvedSettings):
            prefetch.embedder()
        for declared in ("true", None):
            if declared is None:
                monkeypatch.delenv(prefetch.NEW_INSTALL_ENV, raising=False)
            else:
                monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, declared)
            assert prefetch.embedder() == fallback
