"""A virtualRecordId filter longer than OpenSearch's ``index.max_terms_count`` (65,536) on a real cluster.

One ``terms`` query past the limit is refused with HTTP 400. Split into ORed chunks, it answers as the same filter without
the padding does: every hit admitted, the same points in the same order.

Run: OPENSEARCH_HOST=localhost pytest tests/integration/vector_db/test_opensearch_large_terms_filter.py -m integration --timeout=300
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.services.vector_db.filters import FilterTooLarge
from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    VectorPoint,
)
from app.services.vector_db.opensearch.utils import (
    DEFAULT_MAX_TERMS_COUNT,
    MAX_FILTER_TERMS,
)
from tests.integration.vector_db.conftest import make_collection

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

DIM = 32
POINTS = 2_000
ORG = "5f" * 12
LIMIT = 20
WORDS = ("rollback", "runbook", "deploy", "incident", "billing", "invoice", "kernel", "latency")


def _vrid(i: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"os-terms/{i}"))


@pytest.fixture(scope="module")
async def world(opensearch_service) -> AsyncIterator[tuple]:
    rng = np.random.default_rng(7)
    vecs = rng.standard_normal((POINTS, DIM)).astype(np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    name = make_collection("terms")
    try:
        await opensearch_service.create_collection(name, CollectionConfig(embedding_size=DIM, enable_sparse=False))
        await opensearch_service.upsert_points(name, [
            VectorPoint(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"os-terms-point/{i}")),
                dense_vector=vecs[i].tolist(),
                payload={"page_content": f"{WORDS[i % len(WORDS)]} {WORDS[(i * 3) % len(WORDS)]}",
                         "metadata": {"orgId": ORG, "virtualRecordId": _vrid(i)}},
            )
            for i in range(POINTS)
        ], refresh=True)
        admitted = [_vrid(i) for i in range(0, POINTS, 2)]
        yield opensearch_service, name, admitted, rng.standard_normal(DIM).astype(np.float32).tolist()
    finally:
        await opensearch_service.delete_collection(name)


def _filter(vrids: list[str]) -> FilterExpression:
    return FilterExpression(must=[
        FieldCondition(key="metadata.orgId", value=ORG),
        FieldCondition(key="metadata.virtualRecordId", values=vrids),
    ])


def _padded(admitted: list[str], total: int) -> list[str]:
    """``admitted`` spread evenly through ids no point carries, ``total`` in all: the shape of an access list over a
    large corpus. The last id is an admitted one, so every chunk the list is split into, the last included, holds some."""
    pad = iter(str(uuid.uuid5(uuid.NAMESPACE_URL, f"os-terms-pad/{i}")) for i in range(total - len(admitted)))
    step = total / len(admitted)
    slots = {int(total - 1 - k * step) for k in range(len(admitted))}
    real = iter(admitted)
    out = [next(real) if i in slots else next(pad) for i in range(total)]
    chunks = [set(out[i : i + DEFAULT_MAX_TERMS_COUNT]) for i in range(0, total, DEFAULT_MAX_TERMS_COUNT)]
    assert all(chunk & set(admitted) for chunk in chunks)
    return out


async def _ranked(svc, name: str, flt: FilterExpression, query: list[float], text: str | None) -> list[tuple[str, str]]:
    (hits,) = await svc.query_nearest_points(
        name, [HybridSearchRequest(dense_query=query, text_query=text, filter=flt, limit=LIMIT, with_payload=True)]
    )
    return [(h.id, h.payload["metadata"]["virtualRecordId"]) for h in hits]


@pytest.mark.parametrize("total", [65_537, 150_000])
@pytest.mark.parametrize("text", [None, "rollback runbook"], ids=["dense", "hybrid"])
async def test_a_filter_past_the_terms_limit_answers_as_the_same_filter_under_it(world, total, text) -> None:
    svc, name, admitted, query = world
    expected = await _ranked(svc, name, _filter(admitted), query, text)
    got = await _ranked(svc, name, _filter(_padded(admitted, total)), query, text)
    assert len(expected) == LIMIT
    assert got == expected
    assert {vrid for _, vrid in got} <= set(admitted)


@pytest.mark.parametrize("total", [65_537, 150_000])
async def test_count_past_the_terms_limit_counts_the_admitted_points(world, total) -> None:
    svc, name, admitted, _ = world
    assert await svc.count_points(name, _filter(_padded(admitted, total))) == len(admitted)


async def test_past_the_cap_the_search_is_refused_not_cut(world) -> None:
    svc, name, admitted, query = world
    with pytest.raises(FilterTooLarge):
        await _ranked(svc, name, _filter(_padded(admitted, MAX_FILTER_TERMS + 1)), query, None)
