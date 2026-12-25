"""An exact search through ``RetrievalService``: ``search_with_filters(exact=True)`` sends every vector request with
``HybridSearchRequest.exact``, a store's refusal reaches the caller instead of being degraded around, and the admitted points of a
set of virtual records are counted across the collections a search reads."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.retrieval_service import RetrievalService, _QueryPlan
from app.services.vector_db.errors import ExactSearchRefused
from app.services.vector_db.models import FilterExpression
from tests.unit.modules.retrieval.test_search_fanout import _point, _service

pytestmark = pytest.mark.asyncio


async def _sent(exact: bool | None) -> list:
    svc = _service()
    seen: list = []

    async def fan_out(collections, requests, limit, **_kw):  # noqa: ANN202
        seen.extend(requests)
        return [[] for _ in requests]

    svc._fan_out_searches = fan_out  # type: ignore[method-assign]
    plan = None if exact is None else _QueryPlan(exact=exact)
    await svc._run_searches(["a", "b"], FilterExpression(), 5, "org", "user", [[0.1], [0.2]], [None, None], plan=plan)
    return seen


@pytest.mark.parametrize(("exact", "sent"), [(True, True), (False, False), (None, False)])
async def test_the_plan_decides_whether_every_request_is_exact(exact: bool | None, sent: bool) -> None:
    requests = await _sent(exact)
    assert len(requests) == 2 and all(r.exact is sent for r in requests)


async def test_a_store_that_refuses_an_exact_search_is_not_degraded_around() -> None:
    svc = _service(collections=("a_records", "b_records"))
    svc.vector_db_service.transient_search_error = MagicMock(return_value=None)

    async def query(collection_name, requests):  # noqa: ANN202
        if collection_name == "a_records":
            raise ExactSearchRefused("too many candidates")
        return [[_point("other", 0.5, block_id="o")]]

    svc.vector_db_service.query_nearest_points = AsyncMock(side_effect=query)
    with pytest.raises(ExactSearchRefused):
        await svc._fan_out_searches(["a_records", "b_records"], [MagicMock()], limit=10)


async def test_search_with_filters_carries_the_flag_to_the_one_search() -> None:
    svc = RetrievalService.__new__(RetrievalService)
    seen: dict = {}

    async def once(*args, **kwargs):  # noqa: ANN202
        seen.update(kwargs)
        return {"status": "success", "searchResults": []}

    svc._search_with_filters_once = once  # type: ignore[method-assign]
    await svc.search_with_filters(queries=["q"], user_id="u", org_id="o", exact=True)
    assert seen.get("exact") is True
    seen.clear()
    await svc.search_with_filters(queries=["q"], user_id="u", org_id="o")
    assert "exact" not in seen, "a search that does not ask makes the calls it always made"


async def test_admitted_points_are_counted_in_every_collection_the_search_reads() -> None:
    svc = _service(collections=("a_records", "b_records"))
    svc.vector_db_service.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
    svc.vector_db_service.count_points = AsyncMock(side_effect=[7, 5])
    assert await svc.count_record_points("org", "user", ["v1", "v2"]) == 12
    flt = svc.vector_db_service.count_points.await_args_list[0].args[1]
    assert flt == {"must": {"orgId": "org", "virtualRecordId": ["v1", "v2"]}}


async def test_no_virtual_records_have_no_points_and_ask_no_store() -> None:
    svc = _service()
    svc.vector_db_service.count_points = AsyncMock()
    assert await svc.count_record_points("org", "user", []) == 0
    svc.vector_db_service.count_points.assert_not_awaited()
