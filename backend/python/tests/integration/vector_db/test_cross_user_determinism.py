"""Two readers with the same access get the same sources in the same order, on each real vector store.

Runs ``RetrievalService.search_with_filters`` over a real Qdrant, OpenSearch or Redis collection in which
every chunk ties on every leg (tests/support/cross_user_world.py). The graph lists the records in a
different order for each reader, so the filters the stores see differ in order only. Tie handling is
then the only thing that can make the two answers, or two runs of one answer, differ.

Requires: docker compose -f deployment/docker-compose/docker-compose.integration.vector-db.yml up -d
Run: pytest tests/integration/vector_db/test_cross_user_determinism.py -m integration --timeout=300
A backend job selects its own store with -k; a store that is down fails there instead of skipping.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.models import FusionMethod, HybridSearchRequest, VectorPoint
from tests.integration.vector_db.conftest import make_collection
from tests.integration.vector_db.helpers import (
    DIM,
    make_collection_config,
    point_id,
    strict_service,
)
from tests.support import cross_user_world as world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    mod._user_cache.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})), \
            patch.object(mod, "describe_search_records", AsyncMock()):
        yield
    mod._user_cache.clear()


@pytest.fixture(params=["qdrant", "opensearch", "redis"])
def backend(request: pytest.FixtureRequest) -> IVectorDBService:
    """Only the param's own store is requested: each backend job starts one store and selects its params with -k."""
    return strict_service(request, request.param)


@pytest.fixture
async def filled(backend: IVectorDBService) -> AsyncIterator[tuple[IVectorDBService, str]]:
    name = make_collection("determinism")
    await backend.create_collection(name, make_collection_config())
    for field, schema in PAYLOAD_KEYWORD_INDEXES:
        await backend.create_index(name, field, schema)
    expected = len(world.points())
    await backend.upsert_points(name, world.points())
    if backend.get_service_name() == "opensearch":
        await backend.get_service_client().indices.refresh(index=name)
    for _ in range(100):
        if (await backend.get_collection_info(name)).points_count == expected:
            break
        await asyncio.sleep(0.1)
    yield backend, name
    await backend.delete_collection(name)


async def test_equal_access_same_sources(filled: tuple[IVectorDBService, str]) -> None:
    store, name = filled
    runs = {user: [await world.sources(store, name, user) for _ in range(5)] for user in (world.USER_U, world.USER_W)}

    first = runs[world.USER_U][0]
    assert len(first) == 10
    for user, seen in runs.items():
        for run in seen:
            assert run == first, f"{user} saw a different order or other members"


async def test_equal_access_same_sources_across_limits(filled: tuple[IVectorDBService, str]) -> None:
    """A tie at the cut-off picks the same members, whichever reader asks and however often."""
    store, name = filled
    for limit in (1, 3, 7, 10):
        u = [await world.sources(store, name, world.USER_U, limit=limit) for _ in range(3)]
        v = [await world.sources(store, name, world.USER_W, limit=limit) for _ in range(3)]
        assert all(run == u[0] for run in [*u, *v]), f"limit {limit}"


async def test_direct_grant_differs(filled: tuple[IVectorDBService, str]) -> None:
    store, name = filled
    u = await world.sources(store, name, world.USER_U, limit=60)
    v = await world.sources(store, name, world.USER_V, limit=60)
    assert world.EXTRA not in {s[0] for s in u}
    assert world.EXTRA in {s[0] for s in v}
    assert {s[0] for s in u} <= {s[0] for s in v}


async def _fill(store: IVectorDBService, name: str, pts: list[VectorPoint], order: list[int], batch: int) -> None:
    await store.create_collection(name, make_collection_config())
    for field, schema in PAYLOAD_KEYWORD_INDEXES:
        await store.create_index(name, field, schema)
    for start in range(0, len(order), batch):
        await store.upsert_points(name, [pts[i] for i in order[start:start + batch]])
        if store.get_service_name() == "opensearch":
            await store.get_service_client().indices.refresh(index=name)  # a segment per batch
    for _ in range(100):
        if (await store.get_collection_info(name)).points_count == len(pts):
            break
        await asyncio.sleep(0.1)


N = 24  # P1..P24: P_i is i-th on the dense leg and (N + 1 - i)-th on the text leg, so P_i and P_(N+1-i) fuse to exactly the same score


def _symmetric_points() -> list[VectorPoint]:
    """Both legs rank every point on its own score; only the fused scores tie, in pairs (P1 with P24, P2 with P23, ...)."""
    out = []
    for i in range(1, N + 1):
        vector = [1.0, 0.02 * i] + [0.0] * (DIM - 2)
        text = " ".join(["alpha"] * i + ["zz"] * (2 * N - i))  # the same length, more "alpha" the higher i: text rank N + 1 - i
        out.append(VectorPoint(
            id=point_id(f"symmetric-P{i}"), dense_vector=vector,
            payload={"page_content": text, "metadata": {"orgId": world.ORG, "virtualRecordId": f"vr-{i}", "blockId": "b0"},
                     "connectorIds": ["app-drive"], "recordGroupIds": []},
        ))
    return out


async def _ask(store: IVectorDBService, name: str, limit: int) -> list[tuple[str, float]]:
    request = HybridSearchRequest(
        dense_query=[1.0] + [0.0] * (DIM - 1), text_query="alpha", limit=limit, fusion_method=FusionMethod.RRF,
        filter=await store.filter_collection(must={"orgId": world.ORG}),
    )
    (found,) = await store.query_nearest_points(name, [request])
    return [(r.id, r.score) for r in found]


async def _two_copies(backend: IVectorDBService) -> tuple[str, str]:
    pts = _symmetric_points()
    one, two = make_collection("determinism_fwd"), make_collection("determinism_bwd")
    await _fill(backend, one, pts, list(range(N)), batch=N)
    await _fill(backend, two, pts, list(reversed(range(N))), batch=5)
    return one, two


async def test_a_tie_between_fused_scores_does_not_depend_on_how_the_store_was_filled(backend: IVectorDBService) -> None:
    """Points that fuse to the same score come back in id order, on both copies of the corpus.

    The same corpus is written in two orders (a re-index, a replica built from another log). A store that settles an
    exact tie by where a point sits would answer each copy differently, so two readers served from two copies would
    see different sources for one question. The limits cut between the pairs of tied points, so both copies hold the
    same points and only their order is in question.
    """
    one, two = await _two_copies(backend)
    try:
        for limit in (10, 12, 20):
            a, b = await _ask(backend, one, limit), await _ask(backend, two, limit)
            assert a == b, f"limit {limit}"
            by_score: dict[float, list[str]] = {}
            for point, score in a:
                by_score.setdefault(score, []).append(point)
            if backend.get_capabilities().supports_server_side_text_search:  # Qdrant answers dense-only here: its scores are distinct
                assert any(len(ids) > 1 for ids in by_score.values()), "the corpus no longer ties: the test proves nothing"
            # (Qdrant's ties are exercised by test_qdrant_dense_ties_..., below.)
            assert all(ids == sorted(ids) for ids in by_score.values()), f"limit {limit}: a tie not in id order"
    finally:
        await backend.delete_collection(one)
        await backend.delete_collection(two)


async def test_a_tie_at_the_cut_off_keeps_the_same_points_on_every_copy(backend: IVectorDBService, request: pytest.FixtureRequest) -> None:
    """The cut falls inside a pair of tied points: both copies must keep the same one."""
    if backend.get_service_name() != "qdrant":
        # Known gap: which of several tied points make the cut-off is the store's choice (OpenSearch and Redis fuse inside the store, over a
        # window that follows the limit, so the cut cannot be settled by reading deeper without fusing the legs here, as Qdrant's provider
        # does). Qdrant answers dense-only here: nothing ties. strict: once the stores settle it, this turns into a failure to remove.
        request.applymarker(pytest.mark.xfail(strict=True, reason="Known gap, to be closed by fusing the two legs in the service for OpenSearch and Redis (as is done for Qdrant): which of several tied points make the cut-off is the store's choice."))
    one, two = await _two_copies(backend)
    try:
        for limit in (11, 13, 21):
            a, b = await _ask(backend, one, limit), await _ask(backend, two, limit)
            assert {p for p, _ in a} == {p for p, _ in b}, f"limit {limit}"
    finally:
        await backend.delete_collection(one)
        await backend.delete_collection(two)


async def test_ties_inside_a_leg_do_not_depend_on_how_the_store_was_filled(backend: IVectorDBService, request: pytest.FixtureRequest) -> None:
    """Every chunk ties on both legs: the two copies must still agree (only Qdrant, which fuses itself, does today)."""
    if backend.get_service_name() != "qdrant":
        # Known gap: OpenSearch and Redis fuse their legs inside the store, and a tie inside a leg moves the fused scores
        # (a document's rank in each leg decides its score); Qdrant's legs are fused in QdrantUtils.fuse_legs. strict: fixing the stores turns this into a failure to remove.
        request.applymarker(pytest.mark.xfail(strict=True, reason="Known gap, to be closed by fusing the two legs in the service for OpenSearch and Redis (as is done for Qdrant): a tie inside one leg is ranked by the store's own order, which changes the fused scores."))
    pts = world.points()
    n = len(pts)
    one, two = make_collection("determinism_leg_fwd"), make_collection("determinism_leg_bwd")
    try:
        await _fill(backend, one, pts, list(range(n)), batch=n)
        await _fill(backend, two, pts, list(reversed(range(n))), batch=7)
        for limit in (1, 5, 10):
            a = await world.sources(backend, one, world.USER_U, limit=limit)
            b = await world.sources(backend, two, world.USER_W, limit=limit)
            assert a == b, f"limit {limit}"
    finally:
        await backend.delete_collection(one)
        await backend.delete_collection(two)


async def test_qdrant_dense_ties_come_back_in_id_order_and_the_cut_keeps_the_lowest_ids(request: pytest.FixtureRequest) -> None:
    """Qdrant answers a dense-only request with distinct scores in the test above, so it never ties there. Here every point has the same
    vector, so every score ties; two copies written in opposite orders must answer in id order, with the cut keeping the lowest ids."""
    store = strict_service(request, "qdrant")
    pts = [
        dataclasses.replace(p, dense_vector=[1.0] + [0.0] * (DIM - 1), payload={**p.payload, "page_content": "same"})
        for p in _symmetric_points()
    ]
    one, two = make_collection("determinism_qdrant_fwd"), make_collection("determinism_qdrant_bwd")
    ids = sorted(p.id for p in pts)
    try:
        await _fill(store, one, pts, list(range(N)), batch=N)
        await _fill(store, two, pts, list(reversed(range(N))), batch=5)
        for limit in (3, 10, 11):
            request_ = HybridSearchRequest(
                dense_query=[1.0] + [0.0] * (DIM - 1), limit=limit, fusion_method=FusionMethod.RRF,
                filter=await store.filter_collection(must={"orgId": world.ORG}),
            )
            for name in (one, two):
                (found,) = await store.query_nearest_points(name, [request_])
                assert [r.id for r in found] == ids[:limit], f"{name} limit {limit}"
    finally:
        await store.delete_collection(one)
        await store.delete_collection(two)
