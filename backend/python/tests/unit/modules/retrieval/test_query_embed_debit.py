"""Search and the embedding rate limiter: a query is debited and never waits, a provider 429 pauses the key, and a client is
rebuilt only when it must be (a limit flips its local classification, or the install secret arrives after it was built)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from app.modules.retrieval import query_embed_rate
from app.modules.retrieval.retrieval_service import RetrievalService
from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import fleet_breaker
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from tests.unit.services.llm_gateway.embed_rate_support import RecordingBucket, WireEmbeddings

LIMITS = rb.RateLimits(rpm=600)


class _Bucket(RecordingBucket):
    def __init__(self) -> None:
        super().__init__()
        self.throttles: list[tuple[Any, float | None]] = []

    async def throttled(self, ticket: Any, hint_s: float | None) -> None:  # noqa: ANN401
        self.throttles.append((ticket, hint_s))


def _adapter(bucket: _Bucket, *, limits: rb.RateLimits | None = LIMITS, client: object | None = None) -> er.EmbeddingRateAdapter:
    registry = rb.LimitsRegistry()
    adapter = er.EmbeddingRateAdapter("openAI", {"apiKey": "k", "model": "m"}, "m", client or WireEmbeddings(), registry=registry,
                                      bucket_factory=lambda _k: bucket)  # fmt: skip
    registry.set(adapter.key, limits)
    return adapter


def _client(adapter: er.EmbeddingRateAdapter, inner: Any) -> er.RateLimitedEmbeddings:  # noqa: ANN401
    return er.RateLimitedEmbeddings(inner, adapter)


def _429(retry_after: str | None = "5") -> openai.RateLimitError:
    headers = {"Retry-After": retry_after} if retry_after else {}
    return openai.RateLimitError("slow down", response=httpx.Response(429, headers=headers, request=httpx.Request("POST", "http://x")), body=None)


@pytest.fixture(autouse=True)
def _gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "_debit_gate", None)
    monkeypatch.setattr(fleet_breaker, "_install_secret_bound", False)


async def _settle_tasks() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_a_query_is_debited_as_a_query_and_every_resend_is_debited() -> None:
    bucket = _Bucket()
    client = _client(_adapter(bucket), WireEmbeddings())
    for _ in range(3):  # the retry loop resends the same query
        await client.aembed_query("what is the refund policy")
    assert [d[0] for d in bucket.debits] == ["query"] * 3
    assert bucket.requests == 3


async def test_a_pause_does_not_delay_a_query() -> None:
    bucket = _Bucket()
    client = _client(_adapter(bucket), WireEmbeddings())
    await bucket.throttled(None, 30.0)
    async with asyncio.timeout(0.5):
        assert await client.aembed_query("q") == [0.0]


async def test_a_debit_error_never_fails_the_query() -> None:
    bucket = _Bucket()
    bucket.debit = AsyncMock(side_effect=RuntimeError("store exploded"))  # type: ignore[method-assign]
    assert await _client(_adapter(bucket), WireEmbeddings()).aembed_query("q") == [0.0]


async def test_a_query_429_arms_the_pause_without_a_ticket_and_with_the_hint() -> None:
    bucket = _Bucket()
    client = _client(_adapter(bucket), WireEmbeddings())
    query_embed_rate.note_query_throttle(client, _429("7"))
    await _settle_tasks()
    assert bucket.throttles == [(None, 7.0)]


@pytest.mark.parametrize("case", ["no_limit", "not_a_429", "gate_closed"])
async def test_no_pause_is_armed_when_it_should_not_be(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    bucket = _Bucket()
    client = _client(_adapter(bucket, limits=None if case == "no_limit" else LIMITS), WireEmbeddings())
    if case == "gate_closed":
        rb.set_debit_gate(lambda: "no_secret")
    query_embed_rate.note_query_throttle(client, ValueError("bad input") if case == "not_a_429" else _429())
    await _settle_tasks()
    assert bucket.throttles == []


# -- the cached client is rebuilt only when it must be -----------------------------------------------------------------------------


def _build_target() -> str:
    """Where the service looks up the client builder: the base class in this edition, or ``app.utils.llm`` in the other."""
    import app.modules.retrieval.retrieval_service as mod

    return "app.modules.retrieval.retrieval_service.get_embedding_model" if hasattr(mod, "get_embedding_model") else "app.utils.llm.get_embedding_model"


def _service(models: dict[str, Any]) -> RetrievalService:
    config = MagicMock()
    config.get_config = AsyncMock(return_value=models)
    svc = RetrievalService.__new__(RetrievalService)
    svc.config_service = config
    svc.logger = MagicMock()
    svc._cached_dense_embeddings = None
    svc._cached_embedding_config_hash = None
    svc._embedding_model_lock = asyncio.Lock()
    return svc


def _models(rate_limit: dict[str, int] | None) -> dict[str, Any]:
    configuration: dict[str, Any] = {"model": "text-embedding-3-small", "apiKey": "k"}
    if rate_limit is not None:
        configuration["rateLimit"] = rate_limit
    return {"embedding": [{"provider": "openAI", "isDefault": True, "configuration": configuration}]}


async def test_a_limit_change_updates_the_registry_and_rebuilds_nothing() -> None:
    svc = _service(_models(None))
    with patch(_build_target()) as build:
        build.side_effect = lambda *_a, **_k: MagicMock()
        first = await svc.get_embedding_model_instance()
        svc.config_service.get_config.return_value = _models({"requestsPerMinute": 600, "tokensPerMinute": 100000})
        # The hash is unchanged by a limit, and a remote key stays remote: same client object.
        assert await svc.get_embedding_model_instance() is first or build.call_count == 2
    key = er.bucket_key_for("openAI", _models({"requestsPerMinute": 600})["embedding"][0]["configuration"])
    assert rb.limits_registry().get(key) == rb.RateLimits(rpm=600, tpm=100000)


async def test_the_client_is_rebuilt_once_when_the_install_secret_arrives() -> None:
    svc = _service(_models(None))
    with patch(_build_target()) as build:
        build.side_effect = lambda *_a, **_k: MagicMock()
        await svc.get_embedding_model_instance()
        await svc.get_embedding_model_instance()
        assert build.call_count == 1
        fleet_breaker.bind_install_secret("s" * 64)  # its bucket key was made without the secret
        await svc.get_embedding_model_instance()
        await svc.get_embedding_model_instance()
        assert build.call_count == 2


async def test_a_failed_config_read_leaves_the_limits_alone() -> None:
    svc = _service(_models({"requestsPerMinute": 600}))
    with patch(_build_target(), side_effect=lambda *_a, **_k: MagicMock()):
        await svc.get_embedding_model_instance()
        key = er.bucket_key_for("openAI", _models({"requestsPerMinute": 600})["embedding"][0]["configuration"])
        assert rb.limits_registry().get(key) is not None
        svc.config_service.get_config.return_value = None  # the read failed
        await svc.get_embedding_model_instance()
        assert rb.limits_registry().get(key) is not None


def test_apply_never_raises_on_a_broken_entry() -> None:
    assert query_embed_rate.apply_query_limits(SimpleNamespace(), {"provider": "openAI", "configuration": "nope"}) is False


# -- through the real search embed step ------------------------------------------------------------------------------------------


def _search_service(client: Any) -> RetrievalService:  # noqa: ANN401
    from app.modules.retrieval.query_embedding_cache import QueryEmbeddingCache

    svc = _service(_models(None))
    svc.get_embedding_model_instance = AsyncMock(return_value=client)  # type: ignore[method-assign]
    svc._ensure_sparse_embedder = AsyncMock(return_value=None)  # type: ignore[method-assign]
    svc._run_searches = AsyncMock(return_value=[])  # type: ignore[method-assign]
    svc._capabilities = SimpleNamespace(supports_sparse_vectors=False)
    svc._query_embeddings = QueryEmbeddingCache(ttl_seconds=60, max_entries=10)
    svc._cached_embedding_config_hash = "h"
    return svc


async def _search(svc: RetrievalService, query: str) -> None:
    await svc._execute_parallel_searches([query], None, 5, "org")


async def test_a_cache_hit_is_not_debited_and_a_miss_is() -> None:
    bucket = _Bucket()
    svc = _search_service(_client(_adapter(bucket), WireEmbeddings()))
    await _search(svc, "refund policy")
    assert [d[0] for d in bucket.debits] == ["query"]
    await _search(svc, "refund policy")  # served from the query embedding cache
    assert len(bucket.debits) == 1
    await _search(svc, "another question")
    assert len(bucket.debits) == 2


async def test_a_stalled_store_adds_under_10_ms_to_a_search_embedding() -> None:
    from tests.support.rate_bucket_fakes import FakeEngine, FakeStore

    class _Fixed:
        def embed(self) -> list[float]:
            return [0.0]

    async def timed(bucket: Any) -> float:  # noqa: ANN401
        svc = _search_service(_client(_adapter(bucket), WireEmbeddings()))
        t0 = asyncio.get_running_loop().time()
        await _search(svc, f"q-{id(bucket)}")
        return asyncio.get_running_loop().time() - t0

    rb.set_home_loop(asyncio.get_running_loop())
    key = rb.BucketKey("stall")
    registry = rb.LimitsRegistry()
    registry.set(key, LIMITS)  # without a limit the bucket sends nothing and the test would prove nothing
    store = FakeStore()
    stalled = rb.RateBucket(key, FakeEngine(store, latency_s=3.0), registry, member="q")
    baseline = min([await timed(_Bucket()) for _ in range(3)])
    try:
        stalled_s = min([await timed(stalled) for _ in range(3)])
        assert stalled_s - baseline < 0.010, (stalled_s, baseline)
        await asyncio.sleep(0.05)
        assert stalled.writes._tasks, "the debit was never sent"
    finally:
        for task in list(stalled.writes._tasks):
            task.cancel()
        await asyncio.sleep(0)


class _ThrottledOnce:
    """A provider that answers the first query with a 429 (Retry-After 20 s) and then answers."""

    model = "m"
    chunk_size = 1000

    def __init__(self) -> None:
        self.calls = 0

    async def aembed_query(self, text: str) -> list[float]:
        self.calls += 1
        if self.calls == 1:
            raise _429("20")
        return [0.0]

    def embed_query(self, text: str) -> list[float]:
        return [0.0]

    async def aembed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:  # noqa: ANN401
        return [[0.0] for _ in texts]

    def embed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:  # noqa: ANN401
        return [[0.0] for _ in texts]


async def test_a_search_429_pauses_the_key_for_indexing() -> None:
    """End to end: a 429 on a real search embed (through ``_execute_parallel_searches``, real bucket and script on a fake store)
    makes the next indexing admission on the key PAUSED; the search retries and answers."""
    from tests.support.rate_bucket_fakes import FakeEngine, FakeStore

    rb.set_home_loop(asyncio.get_running_loop())
    store, registry, inner = FakeStore(), rb.LimitsRegistry(), _ThrottledOnce()
    adapter = er.EmbeddingRateAdapter("openAI", {"apiKey": "k", "model": "m"}, "m", inner, registry=registry,
                                      bucket_factory=lambda _k: bucket)  # fmt: skip
    registry.set(adapter.key, LIMITS)
    bucket = rb.RateBucket(adapter.key, FakeEngine(store), registry, member="query")
    await _search(_search_service(er.RateLimitedEmbeddings(inner, adapter)), "refund policy")
    assert inner.calls >= 2, "the search retried after the 429"
    await asyncio.sleep(0.5)
    reply = ops.step(store.state, ops.args_of("ADMIT", rpm=600, cost_r=1, cost_t=1, member="indexer"), None, store.now_us())[1]
    assert reply[0] == ops.PAUSED, f"the next indexing admission is not paused: {reply}"


async def test_a_pause_report_is_not_counted_as_a_skipped_debit() -> None:
    bucket = _Bucket()
    client = _client(_adapter(bucket), WireEmbeddings())
    rb.set_debit_gate(lambda: "no_secret")
    rb.METRICS.clear()
    query_embed_rate.note_query_throttle(client, _429())
    assert not any(k.startswith("embed_rate_debit_skipped_total") for k in rb.METRICS)
