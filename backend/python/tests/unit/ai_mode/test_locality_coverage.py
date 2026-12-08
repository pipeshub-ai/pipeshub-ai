"""Every path that builds or calls a model in a Private mode refuses a cloud model: chat, an indexing role, page OCR
with a multimodal model, embeddings at index and query time, the harness's run model and model gateway, the admin's
health check, and a client built earlier and kept (where only the per-request hook stands)."""

from __future__ import annotations

import json
import logging
import secrets
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from app.ai_mode import cache_params, runtime
from app.ai_mode.funnel import AI_MODE_PLACEMENT_REFUSED, ModelNotLocalError
from app.ai_mode.guard import LocalityRefused
from tests.support.ai_mode_world import ModeConfig

CLOUD_MM = {"provider": "openAI", "modelKey": "cloud", "isDefault": True, "isMultimodal": True,
            "configuration": {"model": "gpt-4o", "apiKey": "k"}}
LOCAL = {"provider": "openAICompatible", "modelKey": "local", "locality": "local", "isMultimodal": True,
         "configuration": {"model": "gemma", "endpoint": "http://llm.internal:8080/v1", "apiKey": "k"}}
CLOUD_EMBEDDING = {"provider": "openAI", "configuration": {"model": "text-embedding-3-small", "apiKey": "k"}}


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


def _world(**buckets: Any) -> ModeConfig:  # noqa: ANN401
    config = ModeConfig("cpu", ai_models={"llm": [CLOUD_MM], **buckets})
    runtime.remember_config_service(config)
    return config


def test_the_refusal_names_its_code() -> None:
    assert ModelNotLocalError.code == AI_MODE_PLACEMENT_REFUSED


async def test_chat_refuses_a_cloud_model() -> None:
    from app.utils.llm import build_chat_model

    config = _world()
    with pytest.raises(ModelNotLocalError):
        await build_chat_model(config, "openAI", CLOUD_MM, "gpt-4o")
    assert await build_chat_model(config, "openAICompatible", LOCAL, "gemma") is not None


async def test_an_indexing_role_refuses_a_cloud_default() -> None:
    from app.utils.llm import get_llm_for_role

    config = _world()
    with pytest.raises(ModelNotLocalError):
        await get_llm_for_role(config, "indexing")


async def test_page_ocr_with_a_multimodal_model_refuses_a_cloud_model() -> None:
    """``ocr_textless_pages`` hands textless pages to the VLM OCR strategy, which builds its model here."""
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

    config = _world()
    strategy = VLMOCRStrategy(logging.getLogger("test"), config)  # type: ignore[arg-type]
    with pytest.raises(ModelNotLocalError):
        await strategy._create_llm_from_config(CLOUD_MM)
    assert await strategy._create_llm_from_config(LOCAL) is not None


async def test_embeddings_refuse_a_cloud_model_and_keep_the_built_in_one() -> None:
    from app.utils.llm import build_embeddings, require_embeddings_placement

    config = _world()
    with pytest.raises(ModelNotLocalError):
        await build_embeddings(config, CLOUD_EMBEDDING)
    with pytest.raises(ModelNotLocalError):
        await require_embeddings_placement(config, CLOUD_EMBEDDING)  # asked again before each use of a built client
    await require_embeddings_placement(config, None)


async def test_the_model_gateway_refuses_a_cloud_route() -> None:
    from app.harness.access.configured import ConfiguredModelAccess
    from harness_core.access.errors import RouteNotConfigured
    from harness_core.access.types import PinnedRoute

    config = _world()

    async def transports(*_: object) -> object:
        raise AssertionError("no transport may be built")

    access = ConfiguredModelAccess(config, transports=transports)  # type: ignore[arg-type]
    with pytest.raises(RouteNotConfigured, match="Private AI mode"):
        await access.resolve("org-1", PinnedRoute("openai", "gpt-4o", config_key="cloud", config_model="gpt-4o"))


@pytest.mark.parametrize(("mode", "fail_reads", "refusal"), [
    ("tpu_huge", False, "RouteNotConfigured"), ("cpu", True, "AccessPolicyUnavailable"),
], ids=["unknown-mode", "unreadable-mode"])
async def test_the_model_gateway_answers_an_undecided_mode_in_its_own_error_contract(
    mode: str, fail_reads: bool, refusal: str,
) -> None:
    from app.harness.access.configured import ConfiguredModelAccess
    from harness_core.access import errors

    runtime.reset_for_tests()
    config = ModeConfig(mode, ai_models={"llm": [LOCAL]})
    config.fail_reads = fail_reads
    runtime.remember_config_service(config)

    async def transports(*_: object) -> object:
        raise AssertionError("no transport may be built")

    access = ConfiguredModelAccess(config, transports=transports)  # type: ignore[arg-type]
    with pytest.raises(getattr(errors, refusal)):
        await access._private_mode_allows("org-1", "openAICompatible", LOCAL)


async def test_a_health_check_of_a_cloud_model_is_refused_before_it_runs() -> None:
    from app.api.routes import health

    config = _world()  # held: the runtime keeps only a weak reference
    for model_type, entry in (("llm", CLOUD_MM), ("embedding", CLOUD_EMBEDDING)):
        response = await health._settings_refusal(model_type, entry)
        assert response is not None and response.status_code == 400
        body = json.loads(response.body)
        assert body["message"] == body["error"] and body["code"] == "AI_MODE_MODEL_NOT_LOCAL"
    assert config.reads


@pytest.mark.parametrize("model_type", ["llm", "embedding"])
async def test_a_kept_client_built_in_cloud_mode_sends_nothing_after_the_switch(model_type: str) -> None:
    """A service that built its model before the switch (search's process-wide model) only meets the request hook."""
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_embedding_model, get_generator_model

    config = ModeConfig("cloud")
    runtime.remember_config_service(config)
    sent: list[httpx.Request] = []
    model = get_generator_model("openAI", CLOUD_MM) if model_type == "llm" else get_embedding_model("openAI", CLOUD_EMBEDDING)
    clients = [c for c in find_http_clients(model) if isinstance(c, httpx.AsyncClient)]
    assert clients, f"no async client found for the {model_type} model"
    originals = [c._transport for c in clients]
    try:
        for client in clients:
            client._transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
        config.set_mode("cpu")
        for client in clients:
            with pytest.raises(LocalityRefused):
                await client.post("https://api.openai.com/v1/chat/completions", json={})
        assert sent == []
    finally:
        for client, original in zip(clients, originals):
            client._transport = original


async def test_image_embeddings_keep_the_entry_declared_local() -> None:
    """Indexing builds the image-embedding provider from the dense embedding entry it was configured with."""
    from app.modules.transformers.vectorstore import VectorStore
    from app.utils.llm import build_multimodal_embeddings

    config = _world()
    for locality in ("local", None):
        store = SimpleNamespace(
            embedding_provider="openAICompatible", api_key="k", model_name="clip", region_name=None,
            aws_access_key_id=None, aws_secret_access_key=None, allow_ambient_credentials=False,
            base_url=LOCAL["configuration"]["endpoint"], locality=locality, embedding_size=512,
            dense_embeddings=None, _normalize_image_to_base64=None, logger=logging.getLogger("test"),
        )
        provider_config = VectorStore._multimodal_provider_config(store)  # type: ignore[arg-type]
        if locality == "local":
            assert await build_multimodal_embeddings(config, provider_config) is not None
        else:
            with pytest.raises(ModelNotLocalError):
                await build_multimodal_embeddings(config, provider_config)


async def test_queued_image_batches_are_refused_after_a_switch_to_a_private_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Jina image job built in cloud mode sends its queued batches through a client the per-request hook guards."""
    from app.services.embeddings.multimodal import jina_provider

    config = ModeConfig("cloud")
    runtime.remember_config_service(config)
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        config.set_mode("cpu")  # the admin switches while the first batch is in flight
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.1]} for i in range(32)]})

    class Answered(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
            super().__init__(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(jina_provider, "_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(jina_provider, "httpx", SimpleNamespace(AsyncClient=Answered))
    provider = jina_provider.JinaMultimodalProvider("k", "jina-clip-v2", normalize_fn=lambda image: image)
    results = await provider.embed_images(["img"] * 40)
    assert len(sent) == 1
    assert [r.embedding is not None for r in results] == [True] * 32 + [False] * 8


@pytest.mark.parametrize(("locality", "sends"), [("local", True), (None, False)])
async def test_image_batches_to_an_openai_compatible_server_follow_its_declared_locality(
    locality: str | None, sends: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.embeddings.multimodal import openai_compat_provider
    from app.services.embeddings.multimodal.config import MultimodalProviderConfig
    from app.services.embeddings.multimodal.factory import MultimodalEmbeddingFactory

    config = _world()  # held: the runtime keeps only a weak reference
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

    monkeypatch.setattr(
        openai_compat_provider, "guarded_async_client",
        lambda _endpoint, **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer), **kw),
    )
    provider = MultimodalEmbeddingFactory.create(MultimodalProviderConfig(
        provider="openAICompatible", model_name="clip", base_url=LOCAL["configuration"]["endpoint"],
        locality=locality, normalize_fn=lambda image: image,
    ))
    assert provider is not None
    results = await provider.embed_images(["data:image/png;base64,AAAA"])
    assert bool(sent) is sends and (results[0].embedding is not None) is sends
    assert config.reads


LOCAL_SPEECH = {"provider": "openAICompatible", "locality": "local",
                "configuration": {"endpoint": "http://llm.internal:8080/v1", "model": "tts-1", "apiKey": "k"}}
CLOUD_SPEECH = {"provider": "openAI", "configuration": {"model": "tts-1", "apiKey": "k"}}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request that reached a transport, direct or through a proxy; the environment's proxy applies to all."""
    sent: list[httpx.Request] = []

    async def handle(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=b"audio", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    return sent


@pytest.mark.parametrize(("entry", "built_in"), [(LOCAL_SPEECH, "cpu"), (CLOUD_SPEECH, "cloud")],
                         ids=["local-behind-a-proxy", "cloud-built-before-the-switch"])
async def test_speech_text_is_never_sent_where_a_private_mode_does_not_allow(
    entry: dict[str, Any], built_in: str, wire: list[httpx.Request]
) -> None:
    from app.utils.aimodels import get_tts_model

    config = ModeConfig(built_in)
    runtime.remember_config_service(config)
    adapter = get_tts_model(entry["provider"], entry)
    config.set_mode("cpu")
    with pytest.raises(openai.APIConnectionError):  # the SDK wraps the refusal
        await adapter.synthesize("the text a user asked to hear")
    assert wire == []


async def test_a_media_health_probe_never_reaches_a_local_server_through_a_proxy(wire: list[httpx.Request]) -> None:
    from app.api.routes import health

    config = ModeConfig("cpu")  # held: the runtime keeps only a weak reference
    runtime.remember_config_service(config)
    with pytest.raises(openai.APIConnectionError):  # the SDK wraps the refusal
        await health._probe_openai_listed_model(
            LOCAL_SPEECH["configuration"], "tts-1", "openAICompatible", model=("tts", LOCAL_SPEECH),
        )
    assert wire == []
