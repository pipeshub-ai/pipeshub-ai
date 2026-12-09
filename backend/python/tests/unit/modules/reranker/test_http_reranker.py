"""The rerank client: placement before every call, no redirects, no response text in its errors."""

from __future__ import annotations

import httpx
import pytest

from app.modules.reranker.factory import (
    builtin_client,
    builtin_rerank_url,
    reranker_for_class,
)
from app.modules.reranker.http_reranker import HttpReranker
from app.modules.reranker.interface import RerankerError
from app.modules.reranker.local_model import CPU_RERANKER_MODEL
from app.modules.reranker.wire_formats import CohereWireFormat
from app.utils.model_egress import VettedAsyncBackend

_URL = "http://embedding:8002/v1/rerank"


class Refused(Exception):
    pass


def _client(handler):  # noqa: ANN202
    def factory(url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout, follow_redirects=False)

    return factory


def _reranker(handler, allowed=None) -> HttpReranker:
    async def ok() -> None:
        return None

    return HttpReranker(
        url=_URL, model=CPU_RERANKER_MODEL, wire_format=CohereWireFormat(), timeout_seconds=5,
        allowed=allowed or ok, client_factory=_client(handler),
    )


@pytest.mark.asyncio
async def test_scores_come_back_best_first_and_in_range() -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"results": [
            {"index": 0, "relevance_score": 0.1}, {"index": 2, "relevance_score": 3.0},
            {"index": 9, "relevance_score": 99.0}, {"index": 1, "relevance_score": 1.0},
        ]})

    hits = await _reranker(handler).rerank("q", ["a", "b", "c"])
    assert [(h.index, h.score) for h in hits] == [(2, 3.0), (1, 1.0), (0, 0.1)]
    assert sent[0].url == _URL


@pytest.mark.asyncio
async def test_placement_is_asked_before_every_call_and_a_refusal_sends_nothing() -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"results": []})

    async def refuse() -> None:
        raise Refused

    with pytest.raises(Refused):
        await _reranker(handler, allowed=refuse).rerank("q", ["secret passage"])
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 500])
async def test_an_error_or_a_redirect_names_no_response_text(status) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="echo: secret passage", headers={"location": "http://169.254.169.254/"})

    with pytest.raises(RerankerError) as raised:
        await _reranker(handler).rerank("q", ["secret passage"])
    assert "secret" not in str(raised.value)


@pytest.mark.asyncio
async def test_no_documents_makes_no_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("called")

    assert await _reranker(handler).rerank("q", []) == []


def test_the_cpu_class_is_the_builtin_server_and_the_others_have_none(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://embedding:8002/v1")
    assert builtin_rerank_url() == "http://embedding:8002/v1/rerank"
    reranker = reranker_for_class("cpu_small", config_service=object())
    assert reranker is not None and reranker.model_name == CPU_RERANKER_MODEL
    for other in ("admin", "none", "gpu_base", "gpu_large"):
        assert reranker_for_class(other, config_service=object()) is None


@pytest.mark.asyncio
async def test_the_builtin_client_follows_no_redirect_checks_every_address_and_takes_the_locality_guard(monkeypatch) -> None:
    import sys
    import types

    guarded = []
    fake = types.ModuleType("app.ai_mode.guard")
    fake.guard_http_client = lambda client, model_type, provider, config: guarded.append((client, model_type, provider, config))
    monkeypatch.setitem(sys.modules, "app.ai_mode.guard", fake)
    client = builtin_client(_URL, 5.0)
    async with client:
        assert client.follow_redirects is False
        assert isinstance(client._transport._pool._network_backend, VettedAsyncBackend)
    assert guarded == [(client, "embedding", "default", {"configuration": {}})]


@pytest.mark.asyncio
async def test_the_cpu_reranker_asks_the_orgs_placement_rule(monkeypatch) -> None:
    asked = []

    async def placement(config_service, provider, config, model_name=None, *, what="AI model", model_type="llm") -> None:
        asked.append((provider, what, model_type))
        raise Refused

    monkeypatch.setattr("app.utils.llm.require_placement", placement)
    reranker = reranker_for_class("cpu_small", config_service=object())
    with pytest.raises(Refused):
        await reranker.rerank("q", ["p"])
    assert asked == [("default", "reranker", "embedding")]
