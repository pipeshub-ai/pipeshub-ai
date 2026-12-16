"""Gemini native multimodal image embedding via the ``google-genai`` SDK.

LangChain's ``GoogleGenerativeAIEmbeddings`` only accepts text (see
``langchain_google_genai.embeddings.embed_documents``); there is no
LangChain-level API for embedding raw image bytes with Gemini's multimodal
embedding models (e.g. ``gemini-embedding-2``). This provider calls the
underlying ``google-genai`` SDK client directly — the same client the
LangChain integration wraps — passing the image as a ``types.Part``.
"""

import asyncio
import base64
import logging
from collections.abc import Callable
from typing import Any

from app.services.embeddings.multimodal._concurrent import gather_or_cancel
from app.services.embeddings.multimodal.interface import (
    ImageEmbeddingResult,
    IMultimodalEmbeddingProvider,
)
from app.services.llm_gateway.embedding_gateway import (
    EmbeddingRateLimited,
    get_embedding_gateway,
)
from app.services.llm_gateway.wire import refused_by_allowance
from app.utils.aimodels import vetted_model_configuration
from app.utils.error_class import failure_reason
from app.utils.image_utils import get_mime_type_from_base64

_CONCURRENCY_LIMIT = 5
_DEFAULT_MIME_TYPE = "image/png"
# gemini-embedding-2 is the first Gemini embedding model that accepts image
# input; gemini-embedding-001 is documented as text-only and the experimental
# gemini-embedding-exp-03-07 was shut down. Configuring either leaves every
# image failing with a provider-side error and no obvious cause.
_TEXT_ONLY_MODEL_MARKERS = ("gemini-embedding-001", "gemini-embedding-exp", "text-embedding-")


def supports_image_input(model_name: str | None) -> bool:
    name = (model_name or "").lower()
    return not any(marker in name for marker in _TEXT_ONLY_MODEL_MARKERS)


class GeminiMultimodalProvider(IMultimodalEmbeddingProvider):
    def __init__(
        self,
        api_key: str | None,
        model_name: str | None,
        normalize_fn: Callable[[str], Any] | None = None,
        logger: logging.Logger | None = None,
        sdk_retries: int | None = None,
        *,
        allow_ambient: bool = False,
    ) -> None:
        self.sdk_retries = sdk_retries
        # When refused, the SDK must not read a key from the server environment.
        self.api_key = api_key if allow_ambient else vetted_model_configuration("gemini", {"apiKey": api_key})["apiKey"]
        self.model_name = self._normalize_model_name(model_name)
        # Consumed by IMultimodalEmbeddingProvider.normalize().
        self._normalize_fn = normalize_fn
        self.logger = logger
        if logger and not supports_image_input(model_name):
            logger.warning(
                "Gemini embedding model %r does not accept image input; use "
                "gemini-embedding-2 for multimodal embedding.", model_name,
            )

    @staticmethod
    def _normalize_model_name(model_name: str | None) -> str:
        name = model_name or ""
        return name if name.startswith("models/") else f"models/{name}"

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def embed_images(self, image_base64s: list[str]) -> list[ImageEmbeddingResult]:
        from google import genai
        from google.genai import types

        # google-genai counts attempts (the first request included) and repeats a request after a dropped connection by
        # itself unless retry options are given: with them, the gateway is the one retry layer.
        http_options = (
            types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=self.sdk_retries + 1))
            if self.sdk_retries is not None else None
        )
        client = genai.Client(api_key=self.api_key, http_options=http_options)
        # Every client this provider builds, the health probe's included (it sets no retries): with aiohttp installed the
        # SDK sends async requests through it, where no hook sees them, and sends one again after a lost reply whatever
        # the retry options say. Through httpx it repeats nothing and the AI-mode guard sees every request.
        from app.ai_mode.guard import install_ai_mode_guards
        from app.services.llm_gateway.wire import (
            find_http_clients,
            install_wire_hook,
            route_genai_through_httpx,
        )

        route_genai_through_httpx(client)
        # This client does not come from a model factory, so its requests carry no hooks yet: install them, or a failed
        # request is not counted in the wire scope of the gateway attempt.
        for http in find_http_clients(client):
            install_wire_hook(http)
        install_ai_mode_guards(client, "embedding", "gemini", None)
        semaphore = asyncio.Semaphore(_CONCURRENCY_LIMIT)

        async def embed_single(i: int, image_ref: str) -> ImageEmbeddingResult:
            normalized = await self.normalize(image_ref)
            if not normalized:
                return ImageEmbeddingResult(index=i, error="invalid image data")
            async with semaphore:
                try:
                    raw_bytes = base64.b64decode(normalized)
                    mime_type = get_mime_type_from_base64(normalized) or _DEFAULT_MIME_TYPE
                    response = await get_embedding_gateway().call(
                        lambda: client.aio.models.embed_content(
                            model=self.model_name,
                            contents=[types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)],
                        )
                    )
                    return ImageEmbeddingResult(
                        index=i, embedding=list(response.embeddings[0].values)
                    )
                except EmbeddingRateLimited:
                    raise  # the provider's wait goes to the record handler, which hands the record back
                except Exception as e:
                    if refused_by_allowance(e):
                        raise  # the job's send allowance is spent: not one image's failure
                    reason = failure_reason(e)
                    if self.logger:
                        self.logger.warning(f"Gemini image embed failed for index {i}: {reason}")
                    return ImageEmbeddingResult(index=i, error=reason)

        return await gather_or_cancel(
            [embed_single(i, ref) for i, ref in enumerate(image_base64s)]
        )
