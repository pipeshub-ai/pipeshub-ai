"""How OpenSearch decides between scoring every keyword match with the readable weights and rescoring only the best of them."""

from unittest.mock import AsyncMock

import pytest

from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
)
from app.services.vector_db.opensearch.config import OpenSearchConfig
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.services.vector_db.opensearch.utils import (
    STEMMED_PAGE_CONTENT_FIELD,
    WORDS_SCORED_MAX,
)

_STEMMED = {"mappings": {"properties": {"page_content": {"type": "text", "fields": {STEMMED_PAGE_CONTENT_FIELD.split(".")[1]: {"type": "text"}}}}}}
_PLAIN = {"mappings": {"properties": {"page_content": {"type": "text"}}}}


def _service(searched: int, *, shards: dict | None = None, mappings: dict | None = None) -> OpenSearchService:
    """A service whose points of known access hold no word, while ``searched`` points of the whole search do."""
    service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="b", use_ssl=False, verify_certs=False))
    service.client = AsyncMock()
    service._clause_limit = AsyncMock(return_value=1024)
    service.client.indices.get_mapping.return_value = mappings or {"records": _STEMMED}
    service.client.indices.analyze.side_effect = lambda index, body: {"tokens": [{"token": body["text"]}]}

    async def search(index: str, body: dict) -> dict:
        if "aggs" in body:
            buckets = {name: {"doc_count": 0} for name in body["aggs"]["words"]["filters"]["filters"]}
            return {"hits": {"total": {"value": 0}}, "aggregations": {"words": {"buckets": buckets}}}
        cap = body["track_total_hits"]
        return {"hits": {"total": {"value": min(searched, cap)}}, "_shards": shards or {"total": 1, "successful": 1, "failed": 0}}

    service.client.search.side_effect = search
    return service


def _deferring() -> HybridSearchRequest:
    own = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org-1")])
    return HybridSearchRequest(text_query="falcon", filter=own, scope_filter=ScopeFilter(defer=True), limit=5)


async def _rescored(service: OpenSearchService) -> bool:
    leg, rescore = await service._readable_words_leg("records", _deferring(), 65536, [])
    assert (leg is None) == (rescore is not None)
    return leg is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("searched", "rescored"), [(WORDS_SCORED_MAX, False), (WORDS_SCORED_MAX + 1, True), (500_000, True)])
async def test_the_limit_is_on_the_points_searched_not_on_the_ones_counted(searched: int, rescored: bool) -> None:
    assert await _rescored(_service(searched)) is rescored


@pytest.mark.asyncio
async def test_a_count_some_shards_did_not_answer_bounds_nothing() -> None:
    assert await _rescored(_service(3, shards={"total": 2, "successful": 1, "failed": 1}))


@pytest.mark.asyncio
async def test_an_alias_is_searched_on_the_stemmed_field_when_any_of_its_indices_has_it() -> None:
    service = _service(3, mappings={"old": _PLAIN, "new": _STEMMED})
    assert STEMMED_PAGE_CONTENT_FIELD in await service._query_words("records", "running")
    assert {call.kwargs["index"] for call in service.client.indices.analyze.await_args_list} == {"new"}


@pytest.mark.asyncio
async def test_an_index_without_the_stemmed_field_is_not_asked_for_it() -> None:
    assert STEMMED_PAGE_CONTENT_FIELD not in await _service(3, mappings={"old": _PLAIN})._query_words("old", "running")
