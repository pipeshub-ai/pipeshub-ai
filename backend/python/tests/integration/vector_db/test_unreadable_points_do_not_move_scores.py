"""On a real store, a keyword or combined search answers the same, scores included, whatever matching points its filter leaves out.

Term rarity counted over the whole index, or an average document length, would let another connector's points change the order and the
scores of the ones a reader may open. Run as the other modules here (see ``conftest.py``).
"""

import pytest

from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    VectorPoint,
)
from app.services.vector_db.opensearch.utils import WORDS_SCORED_MAX
from tests.integration.vector_db.conftest import make_collection
from tests.integration.vector_db.helpers import DIM, make_dense, point_id, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]
VISIBILITY_TIMEOUT = 45.0

READABLE = [
    "falcon launch plan", "renewal terms for the customer", "falcon falcon renewal notes with several more words in the body of the text",
    "quarterly renewals and the falcons", "customer onboarding plan", "launch checklist", "ERR_42 falcon-renewal failure",
]
QUERIES = ["falcon renewal", "the falcon", "renewals customer plan", "ERR_42 falcon-renewal", "- falcon", "falcon FALCON", "onlytheirs", "onlytheirs renewal", "the"]
UNREADABLE = {
    "falcon": [f"falcon secret {i}" for i in range(12)],
    "renewal": [f"renewal renewal secret {i} " + "padding " * 60 for i in range(12)],
    "a word nobody else holds": ["onlytheirs"],
}


def _point(text: str, connector: str) -> VectorPoint:
    return VectorPoint(
        id=point_id(connector + text), dense_vector=make_dense([1.0, len(text) / 100]),
        payload={"page_content": text, "connectorIds": [connector], "metadata": {"orgId": "org-1"}},
    )


def _request(query: str, *, combined: bool) -> HybridSearchRequest:
    mine = FilterExpression(must=[
        FieldCondition(key="metadata.orgId", value="org-1"), FieldCondition(key="connectorIds", value="mine"),
    ])
    return HybridSearchRequest(text_query=query, dense_query=make_dense([1.0, 0.2]) if combined else None, filter=mine, limit=5)


async def _answers(svc, col: str) -> list:
    requests = [_request(q, combined=c) for c in (False, True) for q in QUERIES]
    return [[(r.payload["page_content"], round(r.score, 6)) for r in found] for found in await svc.query_nearest_points(col, requests)]


async def _compare(svc) -> None:
    col = make_collection("unreadable")
    try:
        await svc.create_collection(col, CollectionConfig(embedding_size=DIM))
        await svc.upsert_points(col, [_point(t, "mine") for t in READABLE])

        async def all_there(count: int) -> bool:
            if svc.get_service_name() == "opensearch":  # its index shows writes every 30 s
                await svc.client.indices.refresh(index=col)
            return await svc.count_points(col, FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org-1")])) == count

        assert await wait_for(lambda: all_there(len(READABLE)), timeout=VISIBILITY_TIMEOUT)
        alone = await _answers(svc, col)
        assert {t for t, _ in alone[0]} == {t for t in READABLE if "falcon" in t or "renewal" in t}, "stemmed forms match"
        assert alone[3][0][0].startswith("ERR_42")
        total = len(READABLE)
        for word, texts in UNREADABLE.items():
            await svc.upsert_points(col, [_point(t, "theirs") for t in texts])
            total += len(texts)
            assert await wait_for(lambda total=total: all_there(total), timeout=VISIBILITY_TIMEOUT)
            assert await _answers(svc, col) == alone, word
    finally:
        await svc.delete_collection(col)


async def test_redis(redis_service) -> None:
    await _compare(redis_service)


@pytest.mark.parametrize("scored_max", [WORDS_SCORED_MAX, 0], ids=["every match scored", "the best matches rescored"])
async def test_opensearch(opensearch_service, monkeypatch: pytest.MonkeyPatch, scored_max: int) -> None:
    monkeypatch.setattr("app.services.vector_db.opensearch.opensearch.WORDS_SCORED_MAX", scored_max)
    await _compare(opensearch_service)
