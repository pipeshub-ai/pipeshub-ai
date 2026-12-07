"""The ``IReranker`` that calls a rerank HTTP API, such as the built-in embedding server's ``/v1/rerank``.

Every call passes the org's placement rule first (a reranker sees passage text, so it is a model call like any
other), and the connection goes through the guarded client: no redirects, and only addresses the deployment allows.
Errors never carry the response body, which can echo the passages.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from app.modules.reranker.interface import (
    IReranker,
    RerankerError,
    RerankerLoading,
    RerankHit,
)
from app.modules.reranker.wire_formats import RERANKER_STATE_HEADER
from app.utils.model_egress import guarded_async_client

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.reranker.wire_formats import RerankWireFormat


class HttpReranker(IReranker):
    def __init__(
        self,
        *,
        url: str,
        model: str,
        wire_format: RerankWireFormat,
        timeout_seconds: float,
        allowed: Callable[[], Awaitable[None]],
        client_factory: Callable[[str, float], httpx.AsyncClient] | None = None,
    ) -> None:
        """``allowed`` raises when this call may not be made (the placement check); it runs before every call."""
        self._url = url
        self._model = model
        self._wire_format = wire_format
        self._timeout_seconds = timeout_seconds
        self._allowed = allowed
        self._client_factory = client_factory or (lambda url, timeout: guarded_async_client(url, timeout=timeout))

    @property
    def model_name(self) -> str:
        return self._model

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        top_n: int | None = None,
    ) -> list[RerankHit]:
        if not documents:
            return []
        await self._allowed()
        body = self._wire_format.request_body(self._model, query, documents, top_n)
        try:
            async with self._client_factory(self._url, self._timeout_seconds) as client:
                response = await client.post(self._url, json=body)
        except httpx.HTTPError as exc:
            raise RerankerError(f"rerank request failed: {type(exc).__name__}") from exc
        if response.status_code == 503 and response.headers.get(RERANKER_STATE_HEADER) == "loading":
            raise RerankerLoading("the reranker is loading its model")
        if response.status_code >= 400:
            raise RerankerError(f"rerank request returned HTTP {response.status_code}")
        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise RerankerError("rerank response is not JSON") from exc
        hits = [hit for hit in self._wire_format.parse_hits(payload) if 0 <= hit.index < len(documents)]
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits if top_n is None else hits[:top_n]
