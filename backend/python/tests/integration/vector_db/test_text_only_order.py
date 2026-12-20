"""A text-only search (no dense vector: the keyword search) keeps relevance order, and puts only real ties in id order.

Redis answers FT.SEARCH in relevance order but with no score unless asked; a tie-break that treats unscored hits as one big
tie would sort the whole page by id and lose the relevance order. OpenSearch scores its hits (the control).

Requires: docker compose -f deployment/docker-compose/docker-compose.integration.vector-db.yml up -d
Run: pytest tests/integration/vector_db/test_text_only_order.py -m integration --timeout=300
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.models import FusionMethod, HybridSearchRequest, VectorPoint
from tests.integration.vector_db.conftest import make_collection
from tests.integration.vector_db.helpers import (
    DIM,
    make_collection_config,
    point_id,
    strict_service,
)

if TYPE_CHECKING:
    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]
ORG = "org-text-order"


@pytest.fixture(params=["opensearch", "redis"])
def backend(request: pytest.FixtureRequest) -> IVectorDBService:
    return strict_service(request, request.param)


def _points() -> list[VectorPoint]:
    """Relevance for "alpha": more "alpha" in a text of the same length ranks higher. Ids run the other way round (id order is the reverse
    of relevance). Two points hold the same text as the fifth, so three genuinely tie."""
    rows = [(f"vr-{i}", i) for i in range(1, 9)] + [("vr-5-twin-a", 5), ("vr-5-twin-b", 5)]
    return [
        VectorPoint(
            id=point_id(f"text-order-{vrid}"), dense_vector=[1.0] + [0.0] * (DIM - 1),
            payload={"page_content": " ".join(["alpha"] * count + ["zz"] * (20 - count)),
                     "metadata": {"orgId": ORG, "virtualRecordId": vrid}, "connectorIds": ["app"], "recordGroupIds": []},
        )
        for vrid, count in rows
    ]


async def test_text_only_search_keeps_relevance_order_and_breaks_only_real_ties(backend: IVectorDBService) -> None:
    name = make_collection("text_order")
    pts = _points()
    await backend.create_collection(name, make_collection_config())
    try:
        for field, schema in PAYLOAD_KEYWORD_INDEXES:
            await backend.create_index(name, field, schema)
        await backend.upsert_points(name, pts)
        if backend.get_service_name() == "opensearch":
            await backend.get_service_client().indices.refresh(index=name)
        for _ in range(100):
            if (await backend.get_collection_info(name)).points_count == len(pts):
                break
            await asyncio.sleep(0.1)
        request = HybridSearchRequest(
            dense_query=None, text_query="alpha", limit=len(pts), fusion_method=FusionMethod.RRF,
            filter=await backend.filter_collection(must={"orgId": ORG}), with_payload=True,
        )
        for _ in range(3):
            (found,) = await backend.query_nearest_points(name, [request])
            order = [r.payload["metadata"]["virtualRecordId"] for r in found]
            tied = sorted(["vr-5", "vr-5-twin-a", "vr-5-twin-b"], key=lambda v: point_id(f"text-order-{v}"))
            assert order == ["vr-8", "vr-7", "vr-6", *tied, "vr-4", "vr-3", "vr-2", "vr-1"], order
            assert len({r.score for r in found}) > 1, "the store gave no scores: a tie cannot be told from a lost order"
    finally:
        await backend.delete_collection(name)
