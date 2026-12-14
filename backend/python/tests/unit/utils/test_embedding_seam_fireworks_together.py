"""Fireworks and Together embeddings go through the same decoding seam, limits and wire hooks as the other
OpenAI-protocol providers.

Each test talks to an in-process OpenAI-compatible server on loopback (``embedding_fake_server``); the "before" side of
every comparison is the same client built with the adapter switched off.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import openai
import pytest
from openai._models import construct_type
from openai.types import CreateEmbeddingResponse

from app.config.constants.ai_models import REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS
from app.services.llm_gateway.wire import has_wire_hook
from app.utils.aimodels import get_embedding_model
from app.utils.custom_embeddings import TogetherEmbeddings
from app.utils.embedding_response_decoder import EmbeddingResponseError
from tests.support.log_capture import assert_text_free
from tests.unit.utils.embedding_fake_server import (
    FakeEmbeddingServer,
    content_vector,
    make_vectors,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

PROVIDERS = ["together", "fireworks"]
TEXTS = ["alpha", "beta", "gamma", "delta"]


@pytest.fixture
def server() -> Iterator[FakeEmbeddingServer]:
    fake = FakeEmbeddingServer(dims=16).start()
    try:
        yield fake
    finally:
        fake.stop()


def _build(provider: str, url: str, adapted: bool, monkeypatch: pytest.MonkeyPatch, **configuration: Any) -> Any:  # noqa: ANN401
    if not adapted:
        monkeypatch.setattr("app.utils.embedding_response_adapter.decode_embedding_responses", lambda model: model)
    config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": url, **configuration}}
    return get_embedding_model(provider, config)


class TestSameAnswersAsTheUnpatchedClient:
    @pytest.mark.parametrize("mode", ["float", "base64", "honour"])
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_sync_documents_and_query(
        self, server: FakeEmbeddingServer, provider: str, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server.mode = mode
        with monkeypatch.context() as before:
            baseline = _build(provider, server.base_url, False, before)
            expected_docs = baseline.embed_documents(TEXTS)
            expected_query = baseline.embed_query("alpha")
        adapted = _build(provider, server.base_url, True, monkeypatch)
        assert adapted.embed_documents(TEXTS) == expected_docs
        assert adapted.embed_query("alpha") == expected_query
        assert len(expected_docs) == len(TEXTS) and len(expected_docs[0]) == 16

    @pytest.mark.parametrize("mode", ["float", "base64", "honour"])
    @pytest.mark.parametrize("provider", PROVIDERS)
    async def test_async_documents_and_query(
        self, server: FakeEmbeddingServer, provider: str, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server.mode = mode
        with monkeypatch.context() as before:
            baseline = _build(provider, server.base_url, False, before)
            expected_docs = await baseline.aembed_documents(TEXTS)
            expected_query = await baseline.aembed_query("alpha")
        adapted = _build(provider, server.base_url, True, monkeypatch)
        assert await adapted.aembed_documents(TEXTS) == expected_docs
        assert await adapted.aembed_query("alpha") == expected_query

    async def test_together_answers_stay_with_their_callers_under_concurrency(self, monkeypatch: pytest.MonkeyPatch) -> None:
        by_content = FakeEmbeddingServer(dims=16, by_content=True).start()
        try:
            model = _build("together", by_content.base_url, True, monkeypatch)
            batches = [[f"req{r}-chunk{i}" for i in range(5)] for r in range(16)]
            results = await asyncio.gather(*(model.aembed_documents(b) for b in batches))
        finally:
            by_content.stop()
        for batch, got in zip(batches, results, strict=True):
            assert got == [content_vector(text, 16) for text in batch]


class TestTheSdkParseIsNotUsed:
    """With the seam in place no reply is built through the SDK's per-float constructor; without it every one is."""

    @pytest.mark.parametrize("provider", PROVIDERS)
    @pytest.mark.parametrize("adapted", [True, False])
    def test_construct_type_calls(
        self, server: FakeEmbeddingServer, provider: str, adapted: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[Any] = []

        def counting(*, type_: Any, value: object, **kwargs: Any) -> Any:  # noqa: ANN401
            if type_ is CreateEmbeddingResponse:
                calls.append(value)
            return construct_type(type_=type_, value=value, **kwargs)

        model = _build(provider, server.base_url, adapted, monkeypatch)
        monkeypatch.setattr("openai._base_client.construct_type", counting)
        monkeypatch.setattr("openai._legacy_response.construct_type", counting, raising=False)
        monkeypatch.setattr("openai._response.construct_type", counting, raising=False)
        model.embed_documents(TEXTS)
        assert bool(calls) is (not adapted)


class TestRequestsAreUnchanged:
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_the_request_reaches_the_server_as_before(
        self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: dict[bool, dict[str, Any]] = {}
        for adapted in (False, True):
            server.requests.clear()
            with monkeypatch.context() as patch:
                _build(provider, server.base_url, adapted, patch).embed_documents(TEXTS)
            sent[adapted] = server.requests[0]
        before, after = sent[False], sent[True]
        assert after["path"] == before["path"] == "/v1/embeddings"
        assert after["body"] == before["body"]
        for header in ("Authorization", "User-Agent", "Content-Type"):
            assert after["headers"].get(header) == before["headers"].get(header), header
        assert set(before["headers"]) - set(after["headers"]) == set()
        assert set(after["headers"]) - set(before["headers"]) <= {"X-Stainless-Raw-Response"}

    def test_fireworks_keeps_the_sdk_reply_type_with_usage_and_index(
        self, server: FakeEmbeddingServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = _build("fireworks", server.base_url, True, monkeypatch)
        response = model.client.embeddings.create(input=["a", "b"], model="m")
        assert isinstance(response, CreateEmbeddingResponse)
        assert response.usage.total_tokens == 6 and response.usage.prompt_tokens == 6
        assert [item.index for item in response.data] == [0, 1]
        assert [item.embedding for item in response.data] == server.vectors_for(2)

    def test_together_keeps_usage_and_index(self, server: FakeEmbeddingServer, monkeypatch: pytest.MonkeyPatch) -> None:
        model = _build("together", server.base_url, True, monkeypatch)
        response = model.client.create(input="a", model="m")
        assert response["usage"] == {"prompt_tokens": 3, "total_tokens": 3}
        assert [item["index"] for item in response["data"]] == [0]


class TestLimitsAndErrors:
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_the_request_timeout_and_retries_are_those_of_the_other_providers(
        self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = _build(provider, server.base_url, True, monkeypatch)
        sdk = model.client if provider == "fireworks" else model.client._client
        assert sdk.timeout == REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS
        assert sdk.max_retries == 0

    def test_a_requested_sdk_retry_count_does_not_reintroduce_silent_retries(
        self, server: FakeEmbeddingServer
    ) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": server.base_url}}
        for provider in PROVIDERS:
            model = get_embedding_model(provider, config, sdk_retries=3)
            sdk = model.client if provider == "fireworks" else model.client._client
            assert sdk.max_retries == 0

    @pytest.mark.parametrize("status", [401, 429, 500, 503])
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_error_statuses_raise_once_with_the_sdk_error(
        self, server: FakeEmbeddingServer, provider: str, status: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server.statuses[:] = [status] * 5
        model = _build(provider, server.base_url, True, monkeypatch)
        with pytest.raises(openai.APIStatusError) as raised:
            model.embed_documents(TEXTS)
        assert raised.value.status_code == status
        assert len(server.requests) == 1

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_a_timeout_is_the_sdk_timeout_error(
        self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server.delay = 0.6
        model = _build(provider, server.base_url, True, monkeypatch)
        (model.client if provider == "fireworks" else model.client._client).timeout = 0.1
        with pytest.raises(openai.APITimeoutError):
            model.embed_documents(TEXTS)

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_a_truncated_or_short_body_is_a_typed_error_not_a_partial_result(
        self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = _build(provider, server.base_url, True, monkeypatch)
        server.mode = "garbage"
        with pytest.raises(EmbeddingResponseError):
            model.embed_documents(TEXTS)
        server.mode = "float"
        server.short = True
        if provider == "fireworks":  # one request carries every text; Together asks one input at a time
            with pytest.raises(EmbeddingResponseError):
                model.embed_documents(TEXTS)


class TestWireHooksSeeTheRequests:
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_the_gateway_hook_is_on_the_client_the_adapter_sends_through(
        self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = _build(provider, server.base_url, True, monkeypatch)
        http = (model.client if provider == "fireworks" else model.client._client)._client
        assert has_wire_hook(http)
        seen: list[int] = []
        http.event_hooks["response"].append(lambda response: seen.append(response.status_code))
        model.embed_documents(TEXTS)
        assert seen and set(seen) == {200}


class TestTogetherReadsBothReplyShapes:
    """``TogetherEmbeddings`` collected vectors only from an SDK model; a dict reply produced an empty answer."""

    class _Resource:
        def __init__(self, reply: Any) -> None:  # noqa: ANN401
            self.reply = reply

        def create(self, **kwargs: Any) -> Any:  # noqa: ANN401
            return self.reply

    class _AsyncResource(_Resource):
        async def create(self, **kwargs: Any) -> Any:  # type: ignore[override]  # noqa: ANN401
            return self.reply

    @staticmethod
    def _model(resource: Any, async_resource: Any) -> TogetherEmbeddings:  # noqa: ANN401
        return TogetherEmbeddings(api_key="k", model="m", client=resource, async_client=async_resource)

    @pytest.mark.parametrize("shape", ["dict", "model"])
    async def test_documents_and_query(self, shape: str) -> None:
        payload = {
            "object": "list",
            "model": "m",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.5, 0.25]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }
        reply: Any = payload if shape == "dict" else CreateEmbeddingResponse.model_validate(payload)
        model = self._model(self._Resource(reply), self._AsyncResource(reply))
        assert model.embed_documents(["a", "b"]) == [[0.5, 0.25], [0.5, 0.25]]
        assert model.embed_query("a") == [0.5, 0.25]
        assert await model.aembed_documents(["a", "b"]) == [[0.5, 0.25], [0.5, 0.25]]
        assert await model.aembed_query("a") == [0.5, 0.25]


class TestEveryOpenAIProtocolClientGetsTheAdapter:
    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_adapted_once(self, server: FakeEmbeddingServer, provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
        model = _build(provider, server.base_url, True, monkeypatch)
        resources = [model.client.embeddings] if provider == "fireworks" else [model.client, model.async_client]
        for resource in resources:
            assert "create" in vars(resource)
        again = [vars(r)["create"] for r in resources]
        from app.utils.embedding_response_adapter import decode_embedding_responses

        decode_embedding_responses(model)
        assert [vars(r)["create"] for r in resources] == again

    def test_ollama_is_left_alone(self) -> None:
        model = get_embedding_model(
            "ollama", {"isDefault": True, "configuration": {"model": "m", "endpoint": "https://models.example"}}
        )
        for attr in ("client", "async_client"):
            assert "create" not in getattr(getattr(model, attr, None), "__dict__", {})


class TestFireworksUsesTheConfiguredEndpoint:
    """FireworksEmbeddings ignores the base_url it is given and talks to api.fireworks.ai; the seam sets it on its client."""

    def test_the_request_reaches_the_configured_server(self, server: FakeEmbeddingServer, monkeypatch: pytest.MonkeyPatch) -> None:
        model = _build("fireworks", server.base_url, True, monkeypatch)
        assert len(model.embed_documents(TEXTS)) == len(TEXTS)
        assert [r["path"] for r in server.requests] == ["/v1/embeddings"]


class TestLargeRepliesAreDecodedOnAThread:
    """A reply of OFF_LOOP_BODY_BYTES or more is decoded off the loop; a small one inline (no hop)."""

    @staticmethod
    def _record(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        import threading

        from app.utils import embedding_response_adapter as adapter

        threads: list[int] = []
        real = adapter.decode_embedding_response

        def recording(body: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
            threads.append(threading.get_ident())
            return real(body, **kwargs)

        monkeypatch.setattr(adapter, "decode_embedding_response", recording)
        return threads

    async def test_together_large_body_goes_to_a_thread_and_small_stays_inline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import threading

        from app.utils.embedding_response_decoder import OFF_LOOP_BODY_BYTES

        class Big(FakeEmbeddingServer):
            def vectors_for(self, count: int) -> list[list[float]]:
                return make_vectors(count, 30000)

        big, small = Big(mode="float").start(), FakeEmbeddingServer(dims=16).start()
        try:
            threads = self._record(monkeypatch)
            assert len(big.reply_bytes({"input": "x", "model": "m"}, False)) >= OFF_LOOP_BODY_BYTES
            await _build("together", big.base_url, True, monkeypatch).aembed_query("x")
            assert threads and threads[-1] != threading.get_ident()
            threads.clear()
            await _build("together", small.base_url, True, monkeypatch).aembed_query("x")
            assert threads == [threading.get_ident()]
        finally:
            big.stop()
            small.stop()


class TestStoredFireworksEndpointsKeepWorking:  # values that were ignored until now must not break on upgrade
    STOCK = "https://api.fireworks.ai/inference/v1/"

    @pytest.mark.parametrize("stored", ["", "   ", None])
    def test_blank_or_missing_falls_back_to_the_stock_endpoint(self, stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
        assert str(get_embedding_model("fireworks", config).client.base_url) == self.STOCK

    @pytest.mark.parametrize("stored", ["http://[abc", "https://[::1", "http://[bad]/x", "https://gateway.example:bad/inference/v1", "https://gateway.example:99999/v1", "https://gate\x00way.example/v1"])
    def test_a_value_that_does_not_parse_as_a_url_falls_back_to_the_stock_endpoint(self, stored: str) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
        assert str(get_embedding_model("fireworks", config).client.base_url) == self.STOCK

    @pytest.mark.parametrize(
        "stored",
        [
            "https://api.fireworks.ai",
            "https://api.fireworks.ai/",
            "https://api.fireworks.ai/inference/v1",
            "https://api.fireworks.ai/inference/v1/",
            "https://api.fireworks.ai/inference/v1/embeddings",
            "https://API.Fireworks.ai/inference/v1/embeddings/",
            "https://api.fireworks.ai/v1",
            "https://api.fireworks.ai/v1/embeddings",
            "https://api.fireworks.ai./inference/v1",
            "https://api.fireworks.ai/some/other/path",
        ],
    )
    def test_values_on_the_fireworks_host_are_reduced_to_the_base(self, stored: str) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
        assert str(get_embedding_model("fireworks", config).client.base_url) == self.STOCK

    def test_a_scheme_less_value_falls_back_with_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": "api.fireworks.ai/inference/v1"}}
        with caplog.at_level("WARNING"):
            model = get_embedding_model("fireworks", config)
        assert str(model.client.base_url) == self.STOCK
        assert any("not an http(s) URL" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("stored", [123, ["https://x"], "ftp://api.fireworks.ai/inference/v1", "wss://api.fireworks.ai"])
    def test_a_value_that_is_not_an_http_url_falls_back_instead_of_failing_the_common_check(self, stored: Any) -> None:  # noqa: ANN401
        """The stored value was ignored until now, so a non-text or non-http(s) one must fall back to the stock URL, not be refused first."""
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
        assert str(get_embedding_model("fireworks", config).client.base_url) == self.STOCK

    def test_a_metadata_address_is_still_refused(self) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": "http://169.254.169.254/inference/v1"}}
        with pytest.raises(ValueError, match="metadata address"):
            get_embedding_model("fireworks", config)

    @pytest.mark.parametrize("suffix", ["", "/", "/embeddings"])
    def test_another_host_is_used_as_given_minus_an_embeddings_suffix(
        self, server: FakeEmbeddingServer, suffix: str
    ) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": server.base_url + suffix}}
        model = get_embedding_model("fireworks", config)
        assert len(model.embed_documents(TEXTS)) == len(TEXTS)
        assert [r["path"] for r in server.requests] == ["/v1/embeddings"]

    def test_the_resolved_value_reaches_the_limits_and_the_egress_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import aimodels

        seen: list[Any] = []
        real_limits, real_guard = aimodels._set_openai_client_limits_kwargs, aimodels._guard_clients
        monkeypatch.setattr(aimodels, "_set_openai_client_limits_kwargs", lambda k, p=None, e=None: (seen.append(("limits", e)), real_limits(k, p, e))[1])
        monkeypatch.setattr(aimodels, "_guard_clients", lambda m, c, e: (seen.append(("guard", e)), real_guard(m, c, e))[1])
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": ""}}
        get_embedding_model("fireworks", config)
        assert ("limits", aimodels.FIREWORKS_BASE_URL) in seen and ("guard", aimodels.FIREWORKS_BASE_URL) in seen


class TestStoredFireworksEndpointsKeepTheirAccepted:  # what was usable stays so
    @pytest.mark.parametrize("stored", ["  https://gateway.example:8443/v1  ", "https://gateway.example:8443/v1/embeddings"])
    def test_a_valid_custom_host_and_port_is_used_as_given(self, stored: str) -> None:
        config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
        assert str(get_embedding_model("fireworks", config).client.base_url) == "https://gateway.example:8443/v1/"


def test_the_fallback_warning_does_not_log_the_stored_endpoint(caplog: pytest.LogCaptureFixture) -> None:
    stored = "https://user:s3cr3tpw@gateway.example:bad/inference/v1"
    config = {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": stored}}
    with caplog.at_level("WARNING"):
        get_embedding_model("fireworks", config)
    assert_text_free(caplog.records, "s3cr3tpw", "gateway.example")
