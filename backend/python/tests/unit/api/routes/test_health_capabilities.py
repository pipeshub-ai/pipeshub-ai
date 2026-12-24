"""Capability probes in the model health check.

A health check may only claim what it verified. These cover the three things
the check used to assume: that a model accepts bound tools (every agent turn
binds them), that an embedding model flagged multimodal can actually embed an
image (that flag is what routes images into the image pipeline at all), and
that a failed image probe means what the message says it means.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.ai_models import REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from fastapi.responses import JSONResponse

MODULE = "app.api.routes.health"
# The factory is imported lazily inside the probe, so it is patched at its
# source rather than on the route module.
FACTORY = "app.services.embeddings.multimodal.factory.MultimodalEmbeddingFactory"


@pytest.fixture
def mock_request():
    """Same shape as the fixture in `test_health.py` — a request whose
    container yields a logger and a retrieval service."""
    request = MagicMock()
    container = MagicMock()
    container.logger.return_value = MagicMock()
    container.config_service.return_value = MagicMock()

    retrieval = AsyncMock()
    retrieval.collection_name = "test_collection"
    retrieval.vector_db_service = AsyncMock()
    retrieval.get_current_embedding_model_name = AsyncMock(return_value="model-a")
    retrieval.get_embedding_model_name = MagicMock(return_value="model-a")
    container.retrieval_service = AsyncMock(return_value=retrieval)

    request.app = MagicMock(container=container)
    return request


def _llm_config(**overrides) -> dict:
    config = {"provider": "openai", "configuration": {"model": "gpt-4o"}}
    config.update(overrides)
    return config


def _embedding_config(provider: str = "cohere", **overrides) -> dict:
    config = {
        "provider": provider,
        "configuration": {"model": "embed-v4", "apiKey": "sk-test"},
    }
    config.update(overrides)
    return config


def _error(message: str, status: int | None = None) -> Exception:
    exc = Exception(message)
    if status is not None:
        exc.status_code = status
    return exc


class TestToolCallingProbe:
    """Every agent turn binds tools and `_bind_tools` fails the turn rather
    than dropping them, so a model that cannot take tools is unusable for
    agents even though it answers plain prompts."""

    async def test_a_model_that_binds_tools_reports_the_capability(self) -> None:
        model = MagicMock()
        model.bind_tools.return_value = model

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(_llm_config(isMultimodal=False), MagicMock())

        assert resp.status_code == 200
        assert '"tool_calling":true' in resp.body.decode().replace(" ", "")

    async def test_a_model_that_cannot_bind_tools_is_healthy_but_flagged(self) -> None:
        """Still valid for indexing and image description, so this is reported
        rather than fatal — but an admin picking it for agents must be told."""
        model = MagicMock()
        model.bind_tools.side_effect = NotImplementedError("no tool support")

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(_llm_config(isMultimodal=False), MagicMock())

        body = resp.body.decode()
        assert resp.status_code == 200
        assert '"tool_calling":false' in body.replace(" ", "")
        assert "cannot be used for agents" in body

    async def test_a_provider_that_rejects_a_request_carrying_tools(self) -> None:
        model = MagicMock()
        model.bind_tools.return_value = model
        calls = 0

        async def wait_for(awaitable, timeout=None):
            nonlocal calls
            calls += 1
            if calls > 1:      # the tool-bound call
                raise _error("Tools are not supported for this model", 400)
            return "ok"

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", side_effect=wait_for):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(_llm_config(isMultimodal=False), MagicMock())

        assert resp.status_code == 200
        assert '"tool_calling":false' in resp.body.decode().replace(" ", "")

    async def test_a_rate_limit_on_the_tool_probe_is_inconclusive_not_negative(self) -> None:
        """The text probe already proved the model answers; a 429 on the tool
        call says nothing about tool support, so we must not report false."""
        model = MagicMock()
        model.bind_tools.return_value = model
        calls = 0

        async def wait_for(awaitable, timeout=None):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise _error("Rate limit reached", 429)
            return "ok"

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", side_effect=wait_for):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(_llm_config(isMultimodal=False), MagicMock())

        assert '"tool_calling":true' in resp.body.decode().replace(" ", "")


_AZURE_TOOLS_REFUSAL = (
    "Function tools with reasoning_effort are not supported for this model in "
    "/v1/chat/completions. To use function tools, use /v1/responses or set "
    "reasoning_effort to 'none'."
)


class _ApiShapeModel:
    """An OpenAI-family model that refuses tools on Chat Completions the way
    Azure does for gpt-6 models, and accepts them on the Responses API unless
    `refuse_responses` is set."""

    def __init__(self, use_responses_api=None, reasoning=None, reasoning_effort=None,
                 refuse_responses: bool = False) -> None:
        self.use_responses_api = use_responses_api
        self.reasoning = reasoning
        self.reasoning_effort = reasoning_effort
        self.refuse_responses = refuse_responses
        self.copies: list[_ApiShapeModel] = []

    def bind_tools(self, tools: list) -> _ApiShapeModel:
        return self

    async def ainvoke(self, messages: list, config: object = None) -> str:
        if not self.use_responses_api or self.refuse_responses:
            raise _error(_AZURE_TOOLS_REFUSAL, 400)
        return "ok"

    def model_copy(self, update: dict) -> _ApiShapeModel:
        copy = _ApiShapeModel(
            use_responses_api=update.get("use_responses_api", self.use_responses_api),
            reasoning=update.get("reasoning", self.reasoning),
            reasoning_effort=update.get("reasoning_effort", self.reasoning_effort),
            refuse_responses=self.refuse_responses,
        )
        self.copies.append(copy)
        return copy


class TestToolCallingProbeTriesResponsesApi:
    """Azure refuses tools for gpt-6 models on Chat Completions, even with no
    reasoning setting, and accepts them on the Responses API. The agent loop
    switches on that refusal, so the setup check must not report "cannot be
    used for agents" for a model the agent loop can use."""

    async def test_refused_on_chat_completions_accepted_on_responses(self) -> None:
        from app.api.routes.health import _check_tool_calling
        model = _ApiShapeModel()

        assert await _check_tool_calling(model, MagicMock()) is True
        assert len(model.copies) == 1
        assert model.copies[0].use_responses_api is True
        assert model.copies[0].reasoning is None

    async def test_refused_on_both_is_reported(self) -> None:
        from app.api.routes.health import _check_tool_calling
        model = _ApiShapeModel(refuse_responses=True)

        assert await _check_tool_calling(model, MagicMock()) is False

    async def test_a_model_already_on_responses_is_not_retried(self) -> None:
        from app.api.routes.health import _check_tool_calling
        model = _ApiShapeModel(use_responses_api=True, reasoning={"effort": "high"},
                               refuse_responses=True)

        assert await _check_tool_calling(model, MagicMock()) is False
        assert model.copies == []


class TestVisionVerdict:
    """"This model has no vision" is a verdict that tells an admin to disable a
    feature, so it may only be reached from an error that actually says so."""

    @staticmethod
    async def _run(image_error: Exception):
        model = MagicMock()
        model.bind_tools.return_value = model
        calls = 0

        async def wait_for(awaitable, timeout=None):
            nonlocal calls
            calls += 1
            if calls == 2:     # text probe, then image probe
                raise image_error
            return "ok"

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", side_effect=wait_for):
            from app.api.routes.health import perform_llm_health_check
            return await perform_llm_health_check(_llm_config(isMultimodal=True), MagicMock())

    @pytest.mark.parametrize(
        "message",
        [
            "This model does not support image input",
            "Invalid content type: image_url is unsupported",
            "vision is not enabled for this deployment",
        ],
    )
    async def test_capability_errors_produce_the_vision_verdict(self, message: str) -> None:
        resp = await self._run(_error(message, 400))
        assert resp.status_code == 400
        assert "doesn't support images" in resp.body.decode()

    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 401, 403])
    async def test_transient_and_auth_errors_do_not(self, status: int) -> None:
        resp = await self._run(_error("upstream hiccup", status))
        assert "doesn't support images" not in resp.body.decode()

    async def test_a_timeout_is_reported_as_a_timeout(self) -> None:
        resp = await self._run(asyncio.TimeoutError())
        assert resp.status_code == 504
        assert "timed out" in resp.body.decode()

    async def test_an_empty_answer_to_the_image_is_not_a_pass(self) -> None:
        """A model that ignored the image and returned nothing must not be
        reported as vision-capable."""
        model = MagicMock()
        model.bind_tools.return_value = model
        calls = 0

        async def wait_for(awaitable, timeout=None):
            nonlocal calls
            calls += 1
            return "ok" if calls == 1 else "   "

        with patch(f"{MODULE}.get_generator_model", return_value=model), \
             patch("asyncio.wait_for", side_effect=wait_for):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(_llm_config(isMultimodal=True), MagicMock())

        assert resp.status_code == 400
        assert "empty response" in resp.body.decode()

    async def test_the_image_probe_carries_a_question(self) -> None:
        """A bare image block lets a model that ignored it still answer, and
        some gateways reject an image-only user turn outright."""
        model = MagicMock()
        model.bind_tools.return_value = model
        seen: list = []

        async def wait_for(awaitable, timeout=None):
            return "ok"

        def capture(payload):
            seen.append(payload)
            return MagicMock(content="a blue square")

        model.ainvoke = AsyncMock(side_effect=lambda payload: capture(payload))

        with patch(f"{MODULE}.get_generator_model", return_value=model):
            from app.api.routes.health import perform_llm_health_check
            await perform_llm_health_check(_llm_config(isMultimodal=True), MagicMock())

        image_payloads = [
            p for p in seen
            if isinstance(p, list) and isinstance(getattr(p[0], "content", None), list)
        ]
        assert image_payloads, "no multimodal message was sent"
        blocks = image_payloads[0][0].content
        assert any(b.get("type") == "text" for b in blocks)
        assert any(b.get("type") == "image_url" for b in blocks)


_VOYAGE_MULTIMODAL_URL = "https://api.voyageai.com/v1/multimodalembeddings"


class _FakeVoyage:
    """Stands in for `requests.post` in `app.utils.custom_embeddings`, answering in the shape
    https://docs.voyageai.com/reference/multimodal-embeddings-api documents; records every call."""

    def __init__(self, dimension: int = 1024, *, refuse_images: bool = False) -> None:
        self.dimension = dimension
        self.refuse_images = refuse_images
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> MagicMock:
        self.calls.append(kwargs)
        body = kwargs["json"]
        if self.refuse_images and self._is_image_call(kwargs):
            refused = MagicMock(status_code=400, headers={})
            refused.json.return_value = {"detail": "The input is not a valid image."}
            return refused
        count = len(body.get("inputs") or body.get("input") or [])
        response = MagicMock(status_code=200, headers={})
        response.json.return_value = {
            "object": "list",
            "data": [{"object": "embedding", "embedding": [0.01] * self.dimension, "index": i} for i in range(count)],
            "model": body["model"],
            "usage": {"total_tokens": 1},
        }
        return response

    @staticmethod
    def _is_image_call(call: dict) -> bool:
        return any(
            part.get("type") == "image_base64"
            for item in call["json"].get("inputs", []) for part in item["content"]
        )

    def image_calls(self) -> list[dict]:
        return [c for c in self.calls if self._is_image_call(c)]


def _voyage_config(model: str) -> dict:
    return {"provider": "voyage", "configuration": {"model": model, "apiKey": "pa-test-key"}, "isMultimodal": True}


class TestImageEmbeddingProbe:
    """`isMultimodal` on an embedding model is what makes indexing send images
    down the image-embedding path; only a handful of providers implement one."""

    @staticmethod
    def _patch_text_embedding(dimension: int = 1024):
        model = MagicMock()
        model.embed_documents.return_value = [[0.1] * dimension]
        return patch(f"{MODULE}.get_embedding_model", return_value=model)

    async def test_a_provider_without_image_support_fails_the_check(self, mock_request) -> None:
        """Otherwise images are silently never indexed — the runtime only logs
        a warning and returns no points."""
        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            factory.create.return_value = None
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config("openai", isMultimodal=True), MagicMock(),
            )

        body = resp.body.decode()
        assert resp.status_code == 400
        assert "no image-embedding support" in body

    async def test_a_working_multimodal_model_passes(self, mock_request) -> None:
        provider = MagicMock()
        provider.supports_multimodal.return_value = True
        provider.embed_images = AsyncMock(return_value=[MagicMock(embedding=[0.2] * 1024)])

        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            factory.create.return_value = provider
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config(isMultimodal=True), MagicMock(),
            )

        assert resp.status_code == 200
        assert '"multimodal":true' in resp.body.decode().replace(" ", "")

    async def test_image_and_text_vectors_must_share_a_width(self, mock_request) -> None:
        """Both land in one collection, which holds a single vector width."""
        provider = MagicMock()
        provider.supports_multimodal.return_value = True
        provider.embed_images = AsyncMock(return_value=[MagicMock(embedding=[0.2] * 512)])

        with self._patch_text_embedding(1024), \
             patch(FACTORY) as factory:
            factory.create.return_value = provider
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config(isMultimodal=True), MagicMock(),
            )

        assert resp.status_code == 400
        assert "512" in resp.body.decode()

    async def test_a_provider_that_cannot_be_set_up_is_not_called_incapable(
        self, mock_request,
    ) -> None:
        """A missing or refused endpoint is a settings problem; the uncheck
        hint would have the admin switch off a capability over it."""
        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            factory.create.side_effect = ValueError("base_url (endpoint) is required sk-secret")
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config("openAICompatible", isMultimodal=True), MagicMock(),
            )

        body = json.loads(resp.body)
        assert resp.status_code == 400
        assert body["message"] == (
            "PipesHub couldn't set up image embedding for this provider. Check its endpoint "
            "and API key in Workspace → AI Models, then try again."
        )
        assert "hint" not in body["details"]
        assert "sk-secret" not in resp.body.decode()

    async def test_a_model_that_refuses_images_gets_fixed_text(self, mock_request) -> None:
        provider = MagicMock()
        provider.supports_multimodal.return_value = True
        provider.embed_images = AsyncMock(
            side_effect=ValueError("image input is not supported by deployment sk-secret"),
        )

        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            factory.create.return_value = provider
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config(isMultimodal=True), MagicMock(),
            )

        body = json.loads(resp.body)
        assert resp.status_code == 400
        assert body["message"] == "Model cannot embed images."
        assert body["details"]["hint"].startswith("Uncheck Multimodal")
        assert "sk-secret" not in resp.body.decode()

    async def test_an_empty_image_embedding_keeps_the_provider_error_in_the_log(
        self, mock_request,
    ) -> None:
        """A provider's result carries `failure_reason(e)`: the log keeps it, the client gets a fixed message."""
        reason = "auth_expired (HTTPStatusError, HTTP 401)"
        provider = MagicMock()
        provider.supports_multimodal.return_value = True
        provider.embed_images = AsyncMock(return_value=[MagicMock(embedding=None, error=reason)])
        logger = MagicMock()

        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            factory.create.return_value = provider
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config(isMultimodal=True), logger,
            )

        body = json.loads(resp.body)
        assert resp.status_code == 400
        assert body["message"] == (
            "The model returned no embedding for a test image, so images wouldn't be "
            "indexed. Check its API key and endpoint and that it accepts images, then try again."
        )
        # The error is a key/endpoint failure; unchecking Multimodal would not fix it.
        assert "hint" not in body["details"]
        assert reason not in resp.body.decode()
        logged = " ".join(str(arg) for c in logger.warning.call_args_list for arg in c.args)
        assert reason in logged

    async def test_the_image_probe_embeds_through_a_retry_free_build_of_the_checked_model(self, mock_request) -> None:
        """Voyage's image provider embeds through `dense_embeddings`; without it every image fails. Its SDK retries
        would run inside the gateway's, so the probe gets its own build with none; the text model keeps its own."""
        provider = MagicMock()
        provider.supports_multimodal.return_value = True
        provider.embed_images = AsyncMock(return_value=[MagicMock(embedding=[0.2] * 1024)])
        built: list[MagicMock] = []
        build_kwargs: list[dict] = []

        def build_model(**kwargs) -> MagicMock:
            model = MagicMock()
            model.embed_documents.return_value = [[0.1] * 1024]
            built.append(model)
            build_kwargs.append(kwargs)
            return model

        with patch(f"{MODULE}.get_embedding_model", side_effect=build_model), \
             patch(FACTORY) as factory:
            factory.create.return_value = provider
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config(isMultimodal=True), MagicMock(),
            )

        assert resp.status_code == 200
        assert len(built) == 2
        built[0].embed_documents.assert_called()  # the text probe
        assert build_kwargs[0].get("sdk_retries") is None  # the text model keeps its SDK retries
        handed = factory.create.call_args.args[0].dense_embeddings
        assert handed is built[1]
        text_build = {k: v for k, v in build_kwargs[0].items() if k != "sdk_retries"}
        assert build_kwargs[1] == {**text_build, "sdk_retries": 0}  # same provider, config and model

    async def test_voyage_requests_carry_a_finite_timeout(self, mock_request) -> None:
        """They run in `to_thread_settled`, which waits for a stalled request even after a cancel: without a transport
        timeout the probe's own deadline could never answer."""
        fake = _FakeVoyage()
        with patch("app.utils.custom_embeddings.requests.post", new=fake):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, _voyage_config("voyage-multimodal-3"), MagicMock())

        assert resp.status_code == 200, json.loads(resp.body)
        assert fake.image_calls()
        assert {c["timeout"] for c in fake.calls} == {REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS}

    async def test_a_voyage_refusal_of_the_image_is_sent_once(self, mock_request) -> None:
        """A 400 comes back the same however often it is sent: the gateway, the image call's one retry layer, sends it
        once, and the client's own retries must not repeat it underneath."""
        fake = _FakeVoyage(refuse_images=True)
        # No waits between client retries, so a regression fails on the count rather than on the test timeout.
        with patch("app.utils.custom_embeddings.requests.post", new=fake), \
             patch("tenacity.wait_exponential.__call__", return_value=0):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, _voyage_config("voyage-multimodal-3"), MagicMock())

        assert resp.status_code == 400
        assert len(fake.image_calls()) == 1

    @pytest.mark.parametrize("model", ["voyage-multimodal-3", "voyage-multimodal-3.5"])
    async def test_a_voyage_multimodal_model_passes_the_image_probe(self, mock_request, model) -> None:
        """Real model, factory, provider and gateway; only Voyage's HTTP answer is faked."""
        fake = _FakeVoyage()
        with patch("app.utils.custom_embeddings.requests.post", new=fake):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, _voyage_config(model), MagicMock())

        body = json.loads(resp.body)
        assert resp.status_code == 200, body
        assert body["capabilities"]["multimodal"] is True
        image_calls = fake.image_calls()
        assert len(image_calls) == 1
        assert image_calls[0]["url"] == _VOYAGE_MULTIMODAL_URL
        part = image_calls[0]["json"]["inputs"][0]["content"][0]
        assert part["image_base64"].startswith("data:image/png;base64,")

    async def test_each_model_in_a_list_is_image_probed_through_its_own_text_model(self, mock_request) -> None:
        fake = _FakeVoyage()
        with patch("app.utils.custom_embeddings.requests.post", new=fake):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _voyage_config("voyage-multimodal-3, voyage-multimodal-3.5"), MagicMock(),
            )

        assert resp.status_code == 200, json.loads(resp.body)
        assert [c["json"]["model"] for c in fake.image_calls()] == ["voyage-multimodal-3", "voyage-multimodal-3.5"]

    async def test_a_voyage_text_model_flagged_multimodal_fails_the_probe(self, mock_request) -> None:
        """A text model would embed the image's base64 as text: a valid-looking, meaningless vector."""
        fake = _FakeVoyage()
        with patch("app.utils.custom_embeddings.requests.post", new=fake):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, _voyage_config("voyage-3.5"), MagicMock())

        body = json.loads(resp.body)
        assert resp.status_code == 400
        assert "no image-embedding support" in body["message"]
        assert body["details"]["hint"].startswith("Uncheck Multimodal")
        assert fake.calls, "the text probe should still have run"
        assert "data:image" not in json.dumps([c["json"] for c in fake.calls])

    async def test_a_text_only_model_is_not_probed_for_images(self, mock_request) -> None:
        with self._patch_text_embedding(), \
             patch(FACTORY) as factory:
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config("openai"), MagicMock(),
            )

        assert resp.status_code == 200
        factory.create.assert_not_called()


class TestEmbeddingDimensionChecks:
    async def test_ragged_vectors_are_rejected(self, mock_request) -> None:
        """The old code computed this comparison and threw the result away."""
        model = MagicMock()
        model.embed_documents.return_value = [[0.1] * 1024, [0.1] * 512]

        with patch(f"{MODULE}.get_embedding_model", return_value=model), \
             patch(f"{MODULE}._embed_with_timeout", new_callable=AsyncMock,
                   return_value=[[0.1] * 1024, [0.1] * 512]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(
                mock_request, _embedding_config("openai"), MagicMock(),
            )

        assert resp.status_code == 400
        assert "differing sizes" in resp.body.decode()

    async def test_an_ignored_dimensions_override_is_caught(self, mock_request) -> None:
        """A provider that ignores `dimensions` would otherwise build a
        collection of the wrong width, found only when queries return nothing."""
        model = MagicMock()
        config = _embedding_config("openai")
        config["configuration"]["dimensions"] = 256

        with patch(f"{MODULE}.get_embedding_model", return_value=model), \
             patch(f"{MODULE}._embed_with_timeout", new_callable=AsyncMock,
                   return_value=[[0.1] * 1024]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, MagicMock())

        body = resp.body.decode()
        assert resp.status_code == 400
        assert "asked for 256" in body



class TestCollectionGuardFollowsTheActiveModel:
    """The guard rebuilds an empty store at the checked model's size, so it may
    run only for the model that embeds once saved. Adding a model that is not
    the default used to rebuild the store at a size the default never writes."""

    async def _check(self, mock_request, config: dict) -> tuple[JSONResponse, AsyncMock]:
        with patch(f"{MODULE}.get_embedding_model", return_value=MagicMock()), \
             patch(f"{MODULE}._embed_with_timeout", new_callable=AsyncMock,
                   return_value=[[0.1] * 384]), \
             patch(f"{MODULE}._check_collection_compatibility",
                   new_callable=AsyncMock, return_value=None) as guard:
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, MagicMock())
        return resp, guard

    async def test_a_model_that_will_not_embed_leaves_the_store_alone(self, mock_request) -> None:
        resp, guard = await self._check(mock_request, _embedding_config(becomesActive=False))

        assert resp.status_code == 200
        guard.assert_not_awaited()

    async def test_the_model_that_will_embed_is_checked_against_the_store(self, mock_request) -> None:
        resp, guard = await self._check(mock_request, _embedding_config(becomesActive=True))

        assert resp.status_code == 200
        guard.assert_awaited_once()

    async def test_a_caller_that_does_not_say_is_still_checked(self, mock_request) -> None:
        resp, guard = await self._check(mock_request, _embedding_config())

        assert resp.status_code == 200
        guard.assert_awaited_once()

class TestConfigurationWarnings:
    """A setting that is wrong but no longer fatal still has to be reported —
    silently correcting it leaves the config wrong for the next reader."""

    NOVA = (
        "arn:aws:bedrock:ap-south-1:108782071197:inference-profile/"
        "global.amazon.nova-2-lite-v1:0"
    )

    async def _run(self, inner_provider: str, model: str) -> str:
        config = {
            "provider": "bedrock",
            "isReasoning": True,
            "configuration": {"model": model, "provider": inner_provider, "region": "ap-south-1"},
        }
        resp = await _run_llm_check(config)
        assert resp.status_code == 200
        return resp.body.decode()

    async def test_a_mismatched_bedrock_provider_is_reported(self) -> None:
        """Previously this surfaced as Bedrock's own 'extraneous key
        [thinking] is not permitted', which named neither the setting nor the
        model."""
        body = await self._run("anthropic", self.NOVA)

        assert "provider is set to 'anthropic'" in body
        assert "identifies it as 'amazon'" in body
        assert "update the provider" in body

    async def test_a_correct_configuration_says_nothing(self) -> None:
        body = await self._run("amazon", self.NOVA)
        assert "update the provider" not in body

    async def test_a_non_bedrock_provider_is_not_inspected(self) -> None:
        resp = await _run_llm_check(_llm_config())

        assert "update the provider" not in resp.body.decode()


def _model(*, stream_chunks: list[str] | None = None, stream_error: Exception | None = None) -> MagicMock:
    """A chat model that answers, binds tools, and streams — the shape
    `_check_one_llm` probes. `ainvoke`/`astream` are real coroutine functions
    because the probes dispatch on `inspect.iscoroutinefunction`."""
    model = MagicMock()
    model.bind_tools.return_value = model

    async def ainvoke(_payload: object) -> MagicMock:
        return MagicMock(content="ok")

    async def astream(_payload: object) -> AsyncIterator[MagicMock]:
        if stream_error is not None:
            raise stream_error
        for chunk in ("hel", "lo") if stream_chunks is None else stream_chunks:
            yield MagicMock(content=chunk)

    model.ainvoke = ainvoke
    model.astream = astream
    return model


async def _run_llm_check(config: dict, model: MagicMock | None = None) -> JSONResponse:
    from app.api.routes.health import perform_llm_health_check

    with patch(f"{MODULE}.get_generator_model", return_value=model or _model()):
        return await perform_llm_health_check(config, MagicMock())


def _body(response) -> dict:
    import json

    return json.loads(response.body.decode())


class TestContextLength:
    """The configured window decides how much of a document one read returns
    (`resolve_render_budget`) and which prompt scaffolding the model gets.
    Left unset it falls back to a default, which is how a 1M-token model ends
    up behaving like a 128k one — invisible at runtime, so it is said here."""

    async def test_an_unset_window_is_reported_not_assumed_silently(self) -> None:
        response = await _run_llm_check(_llm_config())

        assert response.status_code == 200
        body = _body(response)
        assert "context length is not set" in body["message"]
        from app.api.routes.health import ASSUMED_CONTEXT_LENGTH
        assert body["capabilities"]["context_length"] == ASSUMED_CONTEXT_LENGTH

    async def test_a_configured_window_is_reported_as_configured(self) -> None:
        body = _body(await _run_llm_check(_llm_config(contextLength=1_000_000)))

        assert body["capabilities"]["context_length"] == 1_000_000
        assert "context length is not set" not in body["message"]

    async def test_the_nested_shape_is_read_too(self) -> None:
        """Node sends this on `configuration` for some model kinds."""
        config = _llm_config()
        config["configuration"]["contextLength"] = 200_000

        assert _body(await _run_llm_check(config))["capabilities"]["context_length"] == 200_000

    @pytest.mark.parametrize("value", [0, 12, -1, 99_000_000, "eight thousand"])
    async def test_a_value_that_cannot_be_a_window_is_rejected(self, value: object) -> None:
        response = await _run_llm_check(_llm_config(contextLength=value))

        assert response.status_code == 400
        assert "context window" in _body(response)["message"].lower()

    async def test_an_implausible_window_costs_no_provider_call(self) -> None:
        with patch(f"{MODULE}._check_one_llm", new=AsyncMock()) as probe:
            await _run_llm_check(_llm_config(contextLength=5))

        probe.assert_not_awaited()

    @pytest.mark.parametrize("value", ["128000", 1_024, 20_000_000])
    async def test_the_boundaries_and_a_numeric_string_are_accepted(self, value: object) -> None:
        assert (await _run_llm_check(_llm_config(contextLength=value))).status_code == 200


class TestDefaultReasoningEffort:
    """A model-level default the factory would refuse is caught at save time,
    with a message the admin can act on, rather than as a provider failure."""

    async def test_an_unknown_default_is_rejected_with_the_choices(self) -> None:
        config = _llm_config(isReasoning=True)
        config["configuration"]["defaultReasoningEffort"] = "extreme"

        with patch(f"{MODULE}._check_one_llm", new=AsyncMock()) as probe:
            response = await _run_llm_check(config)

        assert response.status_code == 400
        assert _body(response)["message"] == (
            "This model's default reasoning effort is 'extreme', which isn't a valid "
            "choice. Set it to low, medium, high or max, or remove it to use the "
            "platform default."
        )
        probe.assert_not_awaited()

    async def test_a_valid_default_passes(self) -> None:
        config = _llm_config(isReasoning=True)
        config["configuration"]["defaultReasoningEffort"] = "low"

        assert (await _run_llm_check(config)).status_code == 200


class TestStreamingProbe:
    """Every answer reaches the user through `astream`. A model that only
    supports a blocking call still works, but the whole reply lands at once
    after a long silence — worth reporting, not worth failing."""

    async def test_a_streaming_model_says_so(self) -> None:
        body = _body(await _run_llm_check(_llm_config()))

        assert body["capabilities"]["streaming"] is True
        assert "did not stream" not in body["message"]

    async def test_a_model_that_cannot_stream_is_healthy_with_a_note(self) -> None:
        model = _model(stream_error=NotImplementedError("streaming is not supported"))

        response = await _run_llm_check(_llm_config(), model=model)

        assert response.status_code == 200
        body = _body(response)
        assert body["capabilities"]["streaming"] is False
        assert "did not stream" in body["message"]

    async def test_an_empty_stream_counts_as_not_streaming(self) -> None:
        body = _body(await _run_llm_check(_llm_config(), model=_model(stream_chunks=[])))

        assert body["capabilities"]["streaming"] is False

    async def test_a_transient_failure_does_not_become_a_false_warning(self) -> None:
        """A rate limit says nothing about streaming, and the plain probe has
        already proved the model answers."""
        model = _model(stream_error=_error("429 rate limit exceeded", status=429))

        body = _body(await _run_llm_check(_llm_config(), model=model))

        assert body["capabilities"]["streaming"] is True


@pytest.mark.asyncio
async def test_follow_up_probes_run_together_after_the_text_probe() -> None:
    from app.api.routes.health import _check_one_llm

    started: set[str] = set()
    all_started = asyncio.Event()

    def probe(name: str, result: object) -> Callable[..., Awaitable[object]]:
        async def run(*_args: object, **_kwargs: object) -> object:
            started.add(name)
            if len(started) == 3:
                all_started.set()
            # Run one at a time and this never returns.
            await asyncio.wait_for(all_started.wait(), timeout=2)
            return result

        return run

    with (
        patch(f"{MODULE}.get_generator_model", return_value=MagicMock()),
        patch(f"{MODULE}._invoke_with_timeout", new=AsyncMock(return_value="ok")),
        patch(f"{MODULE}._response_text", return_value="ok"),
        patch(f"{MODULE}._probe_vision", new=probe("vision", None)),
        patch(f"{MODULE}._check_tool_calling", new=probe("tools", True)),
        patch(f"{MODULE}._check_streaming", new=probe("streaming", False)),
    ):
        result = await _check_one_llm(
            {"provider": "openAI", "isMultimodal": True, "configuration": {}},
            "m",
            MagicMock(),
        )

    assert result == {
        "model": "m",
        "sample": "ok",
        "tool_calling": True,
        "streaming": False,
    }


@pytest.mark.asyncio
async def test_a_raising_probe_cancels_the_others_and_keeps_its_exception() -> None:
    from app.api.routes.health import _check_one_llm

    cancelled: list[str] = []

    def slow(name: str) -> Callable[..., Awaitable[None]]:
        async def run(*_args: object, **_kwargs: object) -> object:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        return run

    async def vision_fails(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(0)
        raise asyncio.TimeoutError

    with (
        patch(f"{MODULE}.get_generator_model", return_value=MagicMock()),
        patch(f"{MODULE}._invoke_with_timeout", new=AsyncMock(return_value="ok")),
        patch(f"{MODULE}._response_text", return_value="ok"),
        patch(f"{MODULE}._probe_vision", new=vision_fails),
        patch(f"{MODULE}._check_tool_calling", new=slow("tools")),
        patch(f"{MODULE}._check_streaming", new=slow("streaming")),
    ):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                _check_one_llm(
                    {"provider": "openAI", "isMultimodal": True, "configuration": {}},
                    "m",
                    MagicMock(),
                ),
                timeout=5,
            )

    assert sorted(cancelled) == ["streaming", "tools"]
