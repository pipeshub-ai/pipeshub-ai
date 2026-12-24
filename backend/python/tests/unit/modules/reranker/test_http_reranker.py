"""The rerank client: placement before every call, no redirects, no response text in its errors."""

from __future__ import annotations

import logging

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
async def test_a_reply_larger_than_the_cap_is_a_failed_rerank_and_is_not_parsed(monkeypatch) -> None:
    from app.modules.reranker import http_reranker

    monkeypatch.setattr(http_reranker, "MAX_RESPONSE_BYTES", 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}], "padding": "x" * 200})

    with pytest.raises(RerankerError, match="too large"):
        await _reranker(handler).rerank("q", ["a passage"])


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


# The standard mode's hosted reranker: named by the deployment's environment, asked only through the org's placement
# rule, never reached from a Private mode, and its key only ever a header.
_HOSTED = "https://rerank.example/v2/rerank"
_KEY = "sk-rerank-never-logged"


@pytest.fixture
def hosted_env(monkeypatch):  # noqa: ANN201
    from tests.support.ai_mode_world import clear_proxy_env

    clear_proxy_env(monkeypatch)
    monkeypatch.setenv("RERANKER_URL", _HOSTED)
    monkeypatch.setenv("RERANKER_MODEL", "rerank-v3.5")
    monkeypatch.setenv("RERANKER_API_KEY", _KEY)
    monkeypatch.delenv("RERANKER_WIRE_FORMAT", raising=False)


@pytest.fixture
def wire(monkeypatch):  # noqa: ANN201
    """Every request the hosted client puts on the wire, after its request hooks ran; ``wire.answer`` is what the
    service answers."""
    class Wire(list):
        answer = staticmethod(lambda: httpx.Response(200, json={"results": [
            {"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.2},
        ]}))

    sent = Wire()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return sent.answer()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return sent


def _mode(mode: str):  # noqa: ANN202
    from app.ai_mode import runtime
    from tests.support.ai_mode_world import ModeConfig

    config = ModeConfig(mode)
    runtime.remember_config_service(config)
    return config


@pytest.mark.parametrize(
    "env",
    [{}, {"RERANKER_URL": _HOSTED}, {"RERANKER_MODEL": "rerank-v3.5"},
     {"RERANKER_URL": _HOSTED, "RERANKER_MODEL": "rerank-v3.5", "RERANKER_WIRE_FORMAT": "unknown"}],
    ids=["nothing", "url-only", "model-only", "unknown-wire-format"],
)
def test_the_deployment_names_no_hosted_reranker_without_a_url_a_model_and_a_known_wire_format(monkeypatch, env) -> None:
    from app.modules.reranker.factory import standard_reranker

    for name in ("RERANKER_URL", "RERANKER_MODEL", "RERANKER_API_KEY", "RERANKER_WIRE_FORMAT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert standard_reranker(config_service=object()) is None


@pytest.mark.asyncio
async def test_the_hosted_reranker_sends_the_key_as_a_bearer_header_through_the_guarded_client(hosted_env, wire) -> None:
    from app.modules.reranker.factory import standard_reranker

    reranker = standard_reranker(_mode("cloud"))
    assert reranker is not None and reranker.model_name == "rerank-v3.5"
    hits = await reranker.rerank("q", ["a", "b"])
    assert [h.index for h in hits] == [1, 0]
    [request] = wire
    assert request.url == _HOSTED and request.headers["Authorization"] == f"Bearer {_KEY}"
    async with reranker._client_factory(_HOSTED, 5.0) as client:
        assert client.follow_redirects is False
        assert isinstance(client._transport._pool._network_backend, VettedAsyncBackend)


@pytest.mark.asyncio
async def test_the_voyage_wire_format_is_spoken_when_named(hosted_env, wire, monkeypatch) -> None:
    import json

    from app.modules.reranker.factory import standard_reranker

    monkeypatch.setenv("RERANKER_WIRE_FORMAT", "Voyage")
    wire.answer = lambda: httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.5}]})
    hits = await standard_reranker(_mode("cloud")).rerank("q", ["a"], top_n=1)
    assert [h.index for h in hits] == [0]
    assert json.loads(wire[0].content)["top_k"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["status", "transport", "not-json"])
async def test_a_failed_hosted_rerank_keeps_the_retrieval_order_and_logs_neither_key_nor_text(
    hosted_env, wire, caplog, failure,
) -> None:
    import logging

    from app.modules.reranker.factory import standard_reranker
    from app.modules.retrieval.context.evidence import EvidencePlan, select_evidence
    from app.modules.retrieval.context.ranking import rank_units
    from tests.support.log_capture import assert_not_logged
    from tests.unit.modules.retrieval.context.test_evidence import _world

    def answer() -> httpx.Response:
        if failure == "transport":
            raise httpx.ConnectError(f"refused {_KEY}")
        return httpx.Response(401 if failure == "status" else 200, text=f"bad key {_KEY}: passage about tides")

    wire.answer = answer
    reranker = standard_reranker(_mode("cloud"))
    with pytest.raises(RerankerError) as raised:
        await reranker.rerank("tides", ["passage about tides"])
    assert _KEY not in str(raised.value) and "passage" not in str(raised.value)

    units, records, access = _world(readable=20, denied=0)
    plan = EvidencePlan(
        query="tides moon", language="de", first_stage=50, rerank_top_n=None, keep_max=10, evidence_tokens=None,
        reranker=reranker, hosted=True,
    )
    with caplog.at_level(logging.DEBUG):
        chosen = await select_evidence(units, readable=access, records=records, plan=plan)
    assert chosen.units == rank_units(units, 10) and not chosen.reranked
    assert chosen.rerank == {"documents": 20, "scored": 0, "unscored": 20, "timeouts": 0, "errors": 1, "loading": 0}
    [line] = [r for r in caplog.records if r.getMessage() == "evidence.rerank_failed"]
    assert line.levelno == logging.WARNING and line.exc_info is None
    assert_not_logged(caplog.records, _KEY, "passage about tides")


@pytest.mark.asyncio
async def test_the_hosted_reranker_asks_the_orgs_placement_rule_and_a_refusal_sends_nothing(hosted_env, wire, monkeypatch) -> None:
    from app.modules.reranker.factory import standard_reranker

    asked = []

    async def placement(config_service, provider, config, model_name=None, *, what="AI model", model_type="llm") -> None:
        asked.append((provider, config["configuration"], model_name, what, model_type))
        raise Refused

    monkeypatch.setattr("app.utils.llm.require_placement", placement)
    with pytest.raises(Refused):
        await standard_reranker(config_service=object()).rerank("q", ["p"])
    assert asked == [("reranker", {"endpoint": _HOSTED, "model": "rerank-v3.5"}, "rerank-v3.5", "reranker", "reranker")]
    assert wire == []


@pytest.mark.asyncio
async def test_a_private_mode_never_reaches_the_hosted_reranker(hosted_env, wire) -> None:
    from app.ai_mode.guard import LocalityRefused
    from app.modules.reranker.factory import standard_reranker
    from app.utils.llm import ModelNotAllowedError

    config = _mode("cpu")
    reranker = standard_reranker(config)
    # The placement check refuses before a client is built ...
    with pytest.raises(ModelNotAllowedError):
        await reranker.rerank("q", ["secret passage"])
    # ... and a client built anyway (one that outlived a switch of mode) refuses every request.
    async with reranker._client_factory(_HOSTED, 5.0) as client:
        with pytest.raises(LocalityRefused):
            await client.post(_HOSTED, json={"documents": ["secret passage"]})
    assert wire == []
    config.set_mode("cloud")
    assert await reranker.rerank("q", ["a", "b"])
    assert len(wire) == 1


_SECRET_PATH = "/v2/rerank?token=tok-never-logged"


def _name(monkeypatch, url: str, key: str | None = None) -> None:
    from app.modules.reranker import factory
    from tests.support.ai_mode_world import clear_proxy_env

    clear_proxy_env(monkeypatch)
    factory._note_cleartext_refused.cache_clear()
    monkeypatch.setenv("RERANKER_URL", url)
    monkeypatch.setenv("RERANKER_MODEL", "rerank-v3.5")
    monkeypatch.delenv("RERANKER_WIRE_FORMAT", raising=False)
    if key is None:
        monkeypatch.delenv("RERANKER_API_KEY", raising=False)
    else:
        monkeypatch.setenv("RERANKER_API_KEY", key)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v2/rerank",
        "http://127.0.0.1:8080/rerank",
        "http://localhost:8080/rerank",
        "http://10.2.3.4/rerank",
        "http://192.168.1.20:7997/rerank",
        "http://tei:8080/rerank",
        "http://reranker.search.svc.cluster.local/rerank",
    ],
)
@pytest.mark.parametrize("key", [None, _KEY])
def test_https_anywhere_and_cleartext_to_a_local_or_private_host_are_accepted(monkeypatch, caplog, url, key) -> None:
    from app.modules.reranker.factory import standard_reranker

    _name(monkeypatch, url, key)
    with caplog.at_level("WARNING"):
        assert standard_reranker(object()) is not None
    assert caplog.records == []


@pytest.mark.parametrize("host", ["api.example.com", "8.8.8.8", "169.254.169.254", "reranker.search.svc"])
@pytest.mark.parametrize("key", [None, _KEY])
def test_cleartext_to_any_other_host_names_no_service_and_says_so_once_with_the_host_only(
    monkeypatch, caplog, host, key,
) -> None:
    from app.modules.reranker.factory import standard_reranker
    from tests.support.log_capture import assert_not_logged, logged_line

    _name(monkeypatch, f"http://user:pw-never-logged@{host}:8080{_SECRET_PATH}", key)
    with caplog.at_level("WARNING"):
        assert standard_reranker(object()) is None
        assert standard_reranker(object()) is None
    assert len(caplog.records) == 1
    logged_line(caplog.records, logging.WARNING, host, "https://")
    assert_not_logged(caplog.records, _KEY, "tok-never-logged", "pw-never-logged", "/v2/rerank")


def test_cleartext_through_a_proxy_names_no_service(monkeypatch, caplog) -> None:
    from app.modules.reranker.factory import standard_reranker

    # The proxy would look the name up itself: where the passages then go is not this deployment's to check.
    _name(monkeypatch, "http://tei:8080/rerank")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    assert standard_reranker(object()) is None
    monkeypatch.setenv("NO_PROXY", "tei")
    assert standard_reranker(object()) is not None
    _name(monkeypatch, "https://api.example.com/v2/rerank")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert standard_reranker(object()) is not None


@pytest.mark.asyncio
async def test_a_cleartext_name_that_resolves_outside_the_network_is_never_dialled(monkeypatch) -> None:
    import socket

    from app.ai_mode import guard
    from app.modules.reranker.factory import standard_reranker
    from app.utils.model_egress import backend_wraps

    async def getaddrinfo(host: str, port: int, **_: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(guard.anyio, "getaddrinfo", getaddrinfo)
    _name(monkeypatch, "http://tei:8080/rerank", _KEY)
    reranker = standard_reranker(_mode("cloud"))
    async with reranker._client_factory("http://tei:8080/rerank", 5.0) as client:
        assert backend_wraps(client._transport._pool._network_backend, guard._PrivateOnlyAsyncBackend)
        with pytest.raises(httpx.ConnectError):
            await client.post("http://tei:8080/rerank", json={"documents": ["secret passage"]})
    with pytest.raises(RerankerError) as raised:
        await reranker.rerank("q", ["secret passage"])
    assert _KEY not in str(raised.value)
    # Over https the certificate names the host, so the address needs no such check.
    _name(monkeypatch, _HOSTED)
    async with standard_reranker(_mode("cloud"))._client_factory(_HOSTED, 5.0) as client:
        assert not backend_wraps(client._transport._pool._network_backend, guard._PrivateOnlyAsyncBackend)
