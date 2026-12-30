"""Tests for GeminiMultimodalProvider."""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.embeddings.multimodal.gemini_provider import GeminiMultimodalProvider


class TestGeminiMultimodalProviderModelName:
    def test_adds_models_prefix_when_missing(self) -> None:
        provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2")
        assert provider.model_name == "models/gemini-embedding-2"

    def test_keeps_existing_models_prefix(self) -> None:
        provider = GeminiMultimodalProvider(api_key="k", model_name="models/gemini-embedding-2")
        assert provider.model_name == "models/gemini-embedding-2"


class TestGeminiMultimodalProviderEmbedImages:
    @pytest.mark.asyncio
    async def test_embed_images_success(self) -> None:
        provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2")
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()

        mock_embedding = MagicMock()
        mock_embedding.values = [0.1, 0.2, 0.3]
        mock_response = MagicMock()
        mock_response.embeddings = [mock_embedding]

        mock_client = MagicMock()
        mock_client.aio.models.embed_content = AsyncMock(return_value=mock_response)

        with patch("google.genai.Client", return_value=mock_client):
            results = await provider.embed_images([png_b64])

        assert len(results) == 1
        assert results[0].embedding == [0.1, 0.2, 0.3]

    @pytest.mark.asyncio
    async def test_invalid_image_returns_error(self) -> None:
        provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2")

        with patch("google.genai.Client", return_value=MagicMock()):
            results = await provider.embed_images(["not!valid@base64#"])

        assert len(results) == 1
        assert results[0].embedding is None
        assert results[0].error == "invalid image data"

    @pytest.mark.asyncio
    async def test_api_error_returns_error_result_without_raising(self) -> None:
        logger = MagicMock()
        provider = GeminiMultimodalProvider(
            api_key="k", model_name="gemini-embedding-2", logger=logger
        )
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()

        mock_client = MagicMock()
        mock_client.aio.models.embed_content = AsyncMock(side_effect=RuntimeError("quota exceeded"))

        with patch("google.genai.Client", return_value=mock_client):
            results = await provider.embed_images([png_b64])

        assert len(results) == 1
        assert results[0].embedding is None
        logger.warning.assert_called()

    def test_provider_name(self) -> None:
        provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2")
        assert provider.provider_name == "gemini"


class TestGeminiClientsAreGuarded:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("sdk_retries", [None, 0], ids=["health-probe", "indexing"])
    async def test_every_client_gets_the_ai_mode_guard_and_sends_through_httpx(self, sdk_retries: int | None) -> None:
        """The health probe builds its client with no retries set: that client is guarded too, and its async requests go
        through the httpx client the guard hooks rather than aiohttp, which no hook sees."""
        from google import genai

        from app.ai_mode.guard import GUARD_MARKER
        from app.services.llm_gateway.wire import find_http_clients

        built: list = []
        real_client = genai.Client

        def build(*args: object, **kwargs: object) -> object:
            client = real_client(*args, **kwargs)
            response = MagicMock()
            response.embeddings = [MagicMock(values=[0.1])]
            client.aio.models.embed_content = AsyncMock(return_value=response)
            built.append(client)
            return client

        provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2", sdk_retries=sdk_retries)
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()
        with patch("google.genai.Client", side_effect=build):
            await provider.embed_images([png_b64])

        (client,) = built
        https = find_http_clients(client)
        assert https
        for http in https:
            assert any(getattr(hook, GUARD_MARKER, None) is True for hook in http.event_hooks["request"])
        api = client._api_client
        assert api._http_options.httpx_async_client is api._async_httpx_client
