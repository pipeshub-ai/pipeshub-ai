"""Image-embedding providers report a failure without the provider's text.

A provider puts its response body in the exception message, and the body can echo the request or the account's email
(docs/logging.md, "Model calls outside the agent loop"). Every provider below answers with a body that carries ``MARK``
(an email) and ``SECRET`` (a key-shaped value). The provider's WARNING and ``ImageEmbeddingResult.error`` keep the
class, the exception type and the HTTP status (``failure_reason``), and ``VectorStore._build_image_points`` relays
that result.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError as BotoClientError
from cohere.core.api_error import ApiError
from google.genai.errors import ClientError as GeminiClientError

from app.modules.transformers.vectorstore import VectorStore
from app.services.embeddings.multimodal.bedrock_provider import (
    _TITAN_FAILURE,
    BedrockMultimodalProvider,
)
from app.services.embeddings.multimodal.cohere_provider import CohereMultimodalProvider
from app.services.embeddings.multimodal.gemini_provider import GeminiMultimodalProvider
from app.services.embeddings.multimodal.jina_provider import JinaMultimodalProvider
from app.services.embeddings.multimodal.ollama_provider import OllamaMultimodalProvider
from app.services.embeddings.multimodal.openai_compat_provider import (
    OpenAICompatMultimodalProvider,
)
from app.services.embeddings.multimodal.voyage_provider import VoyageMultimodalProvider
from app.utils.custom_embeddings import VoyageAPIError
from tests.support.log_capture import assert_not_logged
from tests.support.provider_errors import MARK, SECRET, SENTINELS, httpx_error

if TYPE_CHECKING:
    from app.services.embeddings.multimodal.interface import ImageEmbeddingResult

LOGGER = "tests.embeddings.provider-error-text"
BODY = f'{{"detail": "{MARK} {SECRET}"}}'
PROVIDER_TEXT = (*SENTINELS, SECRET)
IMAGE = "aW1hZ2U="
OPENAI_COMPAT = "app.services.embeddings.multimodal.openai_compat_provider.guarded_async_client"
OLLAMA = "app.services.embeddings.multimodal.ollama_provider.guarded_async_client"


def _logger(caplog: pytest.LogCaptureFixture) -> logging.Logger:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    return logging.getLogger(LOGGER)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def _http_client(*, raises: Exception) -> AsyncMock:
    response = MagicMock()
    response.raise_for_status.side_effect = raises
    client = AsyncMock()
    client.post.return_value = response
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


def _assert_text_free(caplog: pytest.LogCaptureFixture, results: list[ImageEmbeddingResult]) -> None:
    assert results and all(r.embedding is None and r.error for r in results)
    assert_not_logged(caplog.records, *PROVIDER_TEXT)
    for result in results:
        for text in PROVIDER_TEXT:
            assert text.lower() not in result.error.lower(), f"{text!r} in result.error: {result.error!r}"


def _bedrock(logger: logging.Logger) -> BedrockMultimodalProvider:
    return BedrockMultimodalProvider(
        model_name="amazon.titan-embed-image-v1", region_name="us-east-1",
        aws_access_key_id="AKID", aws_secret_access_key="secret", logger=logger,
    )


async def _jina(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    provider = JinaMultimodalProvider(api_key="k", model_name="jina-clip-v2", logger=logger)
    with patch("httpx.AsyncClient", return_value=_http_client(raises=httpx_error(422, BODY))):
        return await provider.embed_images([IMAGE])


async def _openai_compat(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    """Both request formats fail: the WARNING holds the first one's failure, the result the second one's."""
    provider = OpenAICompatMultimodalProvider(base_url="http://e/v1", api_key="k", model_name="m", logger=logger)
    with patch(OPENAI_COMPAT, return_value=_http_client(raises=httpx_error(400, BODY))):
        return await provider.embed_images([IMAGE])


async def _ollama(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    provider = OllamaMultimodalProvider(base_url="http://localhost:11434", model_name="llava", logger=logger)
    with patch(OLLAMA, return_value=_http_client(raises=httpx_error(400, BODY))):
        return await provider.embed_images([IMAGE])


async def _cohere(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    provider = CohereMultimodalProvider(api_key="k", model_name="embed-v4.0", logger=logger)
    co = MagicMock()
    co.embed.side_effect = ApiError(status_code=400, body={"message": f"{MARK} {SECRET}"})
    with patch("cohere.ClientV2", return_value=co):
        return await provider.embed_images(["data:image/png;base64," + IMAGE])


async def _gemini(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    provider = GeminiMultimodalProvider(api_key="k", model_name="gemini-embedding-2", logger=logger)
    client = MagicMock()
    client.aio.models.embed_content = AsyncMock(side_effect=GeminiClientError(
        400, {"error": {"code": 400, "message": f"{MARK} {SECRET}", "status": "INVALID_ARGUMENT"}},
    ))
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).decode()
    with patch("google.genai.Client", return_value=client):
        return await provider.embed_images([png])


async def _bedrock_client_error(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    bedrock = MagicMock()
    bedrock.invoke_model.side_effect = BotoClientError(
        {"Error": {"Code": "ValidationException", "Message": f"{MARK} {SECRET}"},
         "ResponseMetadata": {"HTTPStatusCode": 400}},
        "InvokeModel",
    )
    with patch("boto3.client", return_value=bedrock):
        return await _bedrock(logger).embed_images(["AAAA"])


async def _voyage(logger: logging.Logger) -> list[ImageEmbeddingResult]:
    dense = MagicMock()
    dense.batch_size = 2
    dense.aembed_documents = AsyncMock(side_effect=VoyageAPIError(
        f"Voyage API Error. Message: {BODY}", status_code=400,
    ))
    return await VoyageMultimodalProvider(dense_embeddings=dense, logger=logger).embed_images([IMAGE])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("embed", "status"),
    [
        pytest.param(_jina, "HTTP 422", id="jina"),
        pytest.param(_openai_compat, "HTTP 400", id="openai-compatible"),
        pytest.param(_ollama, "HTTP 400", id="ollama"),
        pytest.param(_cohere, "HTTP 400", id="cohere"),
        pytest.param(_gemini, "HTTP 400", id="gemini"),
        pytest.param(_bedrock_client_error, "HTTP 400", id="bedrock"),
        pytest.param(_voyage, "HTTP 400", id="voyage"),
    ],
)
async def test_a_provider_error_keeps_its_status_and_drops_its_text(
    caplog: pytest.LogCaptureFixture, embed, status: str,
) -> None:
    results = await embed(_logger(caplog))

    _assert_text_free(caplog, results)
    assert all(status in r.error for r in results), [r.error for r in results]
    warnings = _warnings(caplog)
    assert warnings and all(status in line for line in warnings), warnings


@pytest.mark.asyncio
async def test_a_titan_failure_in_a_200_body_becomes_a_fixed_message(caplog: pytest.LogCaptureFixture) -> None:
    body = MagicMock()
    body.read.return_value = json.dumps({"message": f"{MARK} {SECRET}"})
    bedrock = MagicMock()
    bedrock.invoke_model.return_value = {"body": body}
    with patch("boto3.client", return_value=bedrock):
        results = await _bedrock(_logger(caplog)).embed_images(["AAAA"])

    _assert_text_free(caplog, results)
    assert results[0].error == _TITAN_FAILURE
    assert any(_TITAN_FAILURE in line for line in _warnings(caplog))


@pytest.mark.asyncio
async def test_a_cohere_oversized_image_names_the_size_limit_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = CohereMultimodalProvider(api_key="k", model_name="embed-v4.0", logger=_logger(caplog))
    co = MagicMock()
    co.embed.side_effect = Exception("image size must be at most 5MB " + MARK)
    with patch("cohere.ClientV2", return_value=co):
        results = await provider.embed_images(["data:image/png;base64," + IMAGE])

    _assert_text_free(caplog, results)
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "size limit" in warnings[0], warnings


@pytest.mark.asyncio
async def test_a_bedrock_unexpected_error_keeps_its_type_and_drops_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bedrock = MagicMock()
    bedrock.invoke_model.side_effect = RuntimeError(f"{MARK} {SECRET}")
    with patch("boto3.client", return_value=bedrock):
        results = await _bedrock(_logger(caplog)).embed_images(["AAAA"])

    _assert_text_free(caplog, results)
    assert "RuntimeError" in results[0].error


@pytest.mark.asyncio
async def test_build_image_points_logs_the_reason_without_the_provider_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The indexing path end to end: a Jina 422 result reaches ``_build_image_points``, which logs the skipped image
    with its index and the reason. Only the vector store's own line is checked here."""
    results = await _jina(logging.getLogger(f"{LOGGER}.provider"))  # the provider's own line is checked above
    store = VectorStore.__new__(VectorStore)
    store.logger = _logger(caplog)
    store.embedding_size = None

    points = store._build_image_points([{"metadata": {}, "description": ""}], results)

    assert points == []
    store_lines = _warnings(caplog)
    assert len(store_lines) == 1, store_lines
    assert "index 0" in store_lines[0] and "HTTP 422" in store_lines[0], store_lines
    assert_not_logged(caplog.records, *PROVIDER_TEXT)
