"""Attaching the rate limiter to embedding clients: which clients get it, that a limit is not a model change, and that a client
with no limit behaves as it did before."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from langchain_core.embeddings import Embeddings

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from app.utils import aimodels
from app.utils.aimodels import (
    RateLimits,
    embedding_config_hash,
    is_local_cpu_embedding_provider,
)

# The hash of each fixture at the commit before the limiter existed. A limit must never be part of it: a rate-limit edit is not a
# model change, and a hash that moved would re-embed every record on upgrade.
GOLDEN = [
    ([{"provider": "openAI", "isDefault": True, "configuration": {"apiKey": "sk-1", "model": "text-embedding-3-small", "endpoint": "https://api.provider.test/v1", "dimensions": 1536}}], "79125bae5d6470fc"),
    ([{"provider": "bedrock", "isDefault": True, "configuration": {"model": "amazon.titan-embed-text-v2:0", "region": "us-east-1", "awsAccessKeyId": "AKIA", "awsAccessSecretKey": "s"}}], "59ef0a53e5b576b0"),
    ([{"provider": "litellmProxy", "isDefault": True, "configuration": {"model": "m", "endpoint": "http://10.0.0.5:4000/v1", "apiKey": "k"}}], "449c8bd0e3b8b1db"),
]
LIMITS = [None, {}, {"requestsPerMinute": 3000}, {"tokensPerMinute": 1_000_000}, {"requestsPerMinute": 10, "tokensPerMinute": 20}]


class Stub(Embeddings):
    model = "stub"

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [0.0]


@pytest.fixture(autouse=True)
def _fixed_identity_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hash folds in an identity-forwarding fingerprint that differs per process; fix it so the literals are comparable."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        "app.services.model_identity.transport.instrument.settings_from_config", lambda _cfg: SimpleNamespace(fingerprint="fp", enabled=False)
    )


def test_the_config_hash_is_the_value_it_had_before_the_limiter() -> None:
    for configs, expected in GOLDEN:
        assert embedding_config_hash(configs) == expected


@pytest.mark.parametrize("limit", LIMITS)
def test_a_rate_limit_value_never_moves_the_config_hash(limit: dict[str, Any] | None) -> None:
    for configs, expected in GOLDEN:
        changed = copy.deepcopy(configs)
        changed[0]["configuration"]["rateLimit"] = limit
        assert embedding_config_hash(changed) == expected
        absent = copy.deepcopy(configs)
        assert embedding_config_hash(absent) == expected


# --- classification --------------------------------------------------------------------------------------------------------


def test_a_private_litellm_endpoint_is_local_until_a_limit_says_otherwise() -> None:
    assert is_local_cpu_embedding_provider("litellmProxy", "http://10.0.0.5:4000/v1") is True
    assert is_local_cpu_embedding_provider("litellmProxy", "http://10.0.0.5:4000/v1", None) is True
    assert is_local_cpu_embedding_provider("litellmProxy", "http://10.0.0.5:4000/v1", RateLimits(rpm=60, tpm=None)) is False
    assert is_local_cpu_embedding_provider("openAICompatible", "http://localhost:8080", RateLimits(rpm=None, tpm=5000)) is False


def test_local_cpu_providers_stay_local_whatever_the_limit() -> None:
    for provider in ("default", "huggingFace", "sentenceTransformers", None):
        assert is_local_cpu_embedding_provider(provider, None, RateLimits(rpm=1, tpm=1)) is True


# --- attachment ------------------------------------------------------------------------------------------------------------


def decorate(provider: str, configuration: dict[str, Any], client: Embeddings | None = None) -> Embeddings:
    return aimodels._decorate_embeddings(client or Stub(), provider, None, {"provider": provider, "configuration": configuration})


def test_a_remote_client_is_wrapped_with_no_limit_and_passes_straight_through() -> None:
    client = Stub()
    out = decorate("openAI", {"apiKey": "k", "model": "m"}, client)
    adapter = er.embed_limiter_of(out)
    assert adapter is not None
    adapter._bucket_factory = lambda key: (_ for _ in ()).throw(AssertionError("no limit: no bucket"))
    assert out.embed_documents(["a", "b"]) == [[0.0], [0.0]]
    assert out.embed_query("q") == [0.0]
    assert adapter.limits is None


@pytest.mark.parametrize("provider", ["default", "huggingFace", "sentenceTransformers"])
def test_a_local_cpu_client_is_never_wrapped(provider: str) -> None:
    out = decorate(provider, {"model": "m", "rateLimit": {"requestsPerMinute": 60}})
    assert er.embed_limiter_of(out) is None
    assert not isinstance(out, er.RateLimitedEmbeddings)


def test_a_self_hosted_endpoint_is_wrapped_only_when_it_carries_a_limit() -> None:
    cfg = {"apiKey": "k", "model": "m", "endpoint": "http://10.0.0.5:4000/v1"}
    assert er.embed_limiter_of(decorate("litellmProxy", cfg)) is None
    assert er.embed_limiter_of(decorate("litellmProxy", {**cfg, "rateLimit": {"requestsPerMinute": 60}})) is not None


def test_the_adapter_is_found_through_a_decorating_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.edition_services as edition

    class Decorated(Embeddings):
        def __init__(self, inner: Embeddings) -> None:
            self.inner_client = inner

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return self.inner_client.embed_documents(texts)

        def embed_query(self, text: str) -> list[float]:
            return self.inner_client.embed_query(text)

    monkeypatch.setattr(edition, "decorate_embeddings", lambda emb, provider, model, config: Decorated(emb))
    out = decorate("openAI", {"apiKey": "k", "model": "m"})
    assert isinstance(out, Decorated)
    adapter = er.embed_limiter_of(out)
    assert adapter is not None and adapter.provider == "openAI"


def test_the_limiter_of_a_plain_object_is_none() -> None:
    assert er.embed_limiter_of(object()) is None
    assert er.embed_limiter_of(None) is None


def test_unwrapping_stops_after_eight_levels() -> None:
    class Layer:
        def __init__(self, inner: object) -> None:
            self.inner = inner

    adapter = er.EmbeddingRateAdapter("openAI", {}, "m", Stub(), registry=rb.LimitsRegistry())
    deep: object = Layer(Stub())
    deep.inner._pipeshub_rate_adapter = adapter  # type: ignore[attr-defined]
    assert er.embed_limiter_of(deep) is adapter
    for _ in range(9):
        deep = Layer(deep)
    assert er.embed_limiter_of(deep) is None


def test_the_dimension_probe_key_looks_beneath_the_wrapper() -> None:
    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway

    class Named(Stub):
        model = "text-embedding-3-small"
        openai_api_key = "sk-A"

    a, b = Named(), Named()
    b.openai_api_key = "sk-B"
    wrapped_a = decorate("openAI", {"apiKey": "sk-A", "model": "m"}, a)
    wrapped_b = decorate("openAI", {"apiKey": "sk-B", "model": "m"}, b)
    gateway = EmbeddingGateway.__new__(EmbeddingGateway)
    assert gateway._dimension_key(wrapped_a) == gateway._dimension_key(a)
    assert gateway._dimension_key(wrapped_a) != gateway._dimension_key(wrapped_b)  # two credentials, two sizes
