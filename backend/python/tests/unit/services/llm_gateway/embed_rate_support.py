"""Fakes shared by the embedding rate adapter tests: a recording bucket, embeddings that really send HTTP requests through the wire
hooks, and a registry with one configured key."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from langchain_core.embeddings import Embeddings

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import wire


class RecordingBucket:
    """Stands in for ``RateBucket``: records debits, never touches a store."""

    def __init__(self) -> None:
        self.debits: list[tuple[str, int, int]] = []  # kind, requests, tokens

    async def debit(self, cost: rb.Cost, *, kind: str) -> None:
        self.debits.append((kind, cost.requests, cost.tokens))

    def debit_threadsafe(self, cost: rb.Cost, *, kind: str) -> None:
        self.debits.append((kind, cost.requests, cost.tokens))

    @property
    def requests(self) -> int:
        return sum(d[1] for d in self.debits)


class WireEmbeddings(Embeddings):
    """Sends ``requests_per_call`` real HTTP requests per call through httpx clients that carry the wire hooks."""

    def __init__(self, requests_per_call: int = 1, *, fail: bool = False) -> None:
        self.requests_per_call = requests_per_call
        self.fail = fail
        handler = lambda request: httpx.Response(429 if fail else 200, json={})  # noqa: E731
        self.client = httpx.Client(transport=httpx.MockTransport(handler))
        self.async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        wire.install_wire_hook(self.client)
        wire.install_wire_hook(self.async_client)
        self.model = "m"
        self.chunk_size = 1000

    def embed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:  # noqa: ANN401
        for _i in range(self.requests_per_call):
            self.client.post("http://provider.test/embeddings")
        if self.fail:
            raise RuntimeError("provider refused")
        return [[0.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    async def aembed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:  # noqa: ANN401
        await asyncio.gather(*(self.async_client.post("http://provider.test/embeddings") for _ in range(self.requests_per_call)))
        if self.fail:
            raise RuntimeError("provider refused")
        return [[0.0] for _ in texts]

    async def aembed_query(self, text: str) -> list[float]:
        return (await self.aembed_documents([text]))[0]


class World:
    """A registry with one limited key, an adapter over it, and the wrapper around ``client``."""

    def __init__(self, client: Embeddings, *, provider: str = "openAI", limits: rb.RateLimits | None = rb.RateLimits(rpm=3000, tpm=1_000_000),
                 configuration: dict[str, Any] | None = None) -> None:  # fmt: skip
        self.registry = rb.LimitsRegistry()
        self.bucket = RecordingBucket()
        self.builds = 0
        self.configuration = configuration or {"apiKey": "k-1", "model": "m", "endpoint": "https://api.provider.test/v1"}
        self.adapter = er.EmbeddingRateAdapter(
            provider, self.configuration, "m", client, registry=self.registry, bucket_factory=self._factory,
        )
        self.registry.set(self.adapter.key, limits)
        self.wrapper = er.RateLimitedEmbeddings(client, self.adapter)

    def _factory(self, key: rb.BucketKey) -> Any:  # noqa: ANN401
        self.builds += 1
        return self.bucket
