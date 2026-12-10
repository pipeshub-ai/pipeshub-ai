"""The Redis vector store bounds the searches each event loop runs at once, across requests."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.services.vector_db.models import HybridSearchRequest
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.redis_vector import RedisVectorService

if TYPE_CHECKING:
    import pytest


def _service(monkeypatch: pytest.MonkeyPatch, inflight: str) -> tuple[RedisVectorService, dict[str, int]]:
    monkeypatch.setenv("REDIS_VECTOR_MAX_INFLIGHT_SEARCHES", inflight)
    svc = RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    svc.client = object()  # only `_assert_connected` reads it; the search itself is stubbed
    seen = {"now": 0, "peak": 0, "ran": 0}

    async def search(idx: str, collection: str, req: HybridSearchRequest) -> list:
        seen["now"] += 1
        seen["peak"] = max(seen["peak"], seen["now"])
        await asyncio.sleep(0.01)
        seen["now"] -= 1
        seen["ran"] += 1
        return []

    svc._run_single_hybrid_query = search  # type: ignore[method-assign]
    return svc, seen


async def test_concurrent_requests_share_one_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    svc, seen = _service(monkeypatch, "3")
    requests = [HybridSearchRequest(dense_query=[0.1], limit=5) for _ in range(4)]

    results = await asyncio.gather(*[svc.query_nearest_points("c", requests) for _ in range(5)])

    assert seen["ran"] == 20
    assert all(len(r) == 4 for r in results)
    # Each call alone may fan out to 8; five at once still run no more than the process bound.
    assert seen["peak"] == 3


async def test_bad_value_keeps_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    svc, _ = _service(monkeypatch, "0")
    assert svc._inflight_searches == 32
