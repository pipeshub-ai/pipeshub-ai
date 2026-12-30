"""The dense leg re-scores one pool for the collection instead of one per segment, where that reads less and is as accurate."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client.http.models import Filter

from app.services.vector_db.models import (
    BinaryEncoding,
    DenseQuantization,
    FilterExpression,
    HybridSearchRequest,
    QuantizationType,
    SparseVector,
    TurboBits,
)
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.qdrant.utils import (
    MIN_RESCORE_POOL,
    RESCORE_POOL_FACTOR,
    QdrantUtils,
    rescored_once,
)

BITS2 = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2)
INT8 = DenseQuantization(QuantizationType.SCALAR)


def _legs(quantization: DenseQuantization | None = BITS2, *, limit: int = 50, exact: bool = False) -> list:
    flt = QdrantUtils.build_conditions_generic({"orgId": "o1", "virtualRecordId": ["v1", "v2"]})
    return QdrantUtils.search_request_to_qdrant(
        HybridSearchRequest(dense_query=[0.1, 0.2], sparse_query=SparseVector(indices=[1], values=[1.0]),
                            filter=FilterExpression(must=flt), limit=limit, exact=exact),
        quantization, acorn=True, scoped_idf=True,
    )


def test_the_quantized_copy_picks_one_pool_and_only_that_is_scored_on_the_originals() -> None:
    dense, _ = _legs()
    sent = rescored_once(dense, BITS2, 12)
    (pool,) = sent.prefetch
    assert pool.limit == dense.limit * 2 * RESCORE_POOL_FACTOR
    assert pool.params.quantization.rescore is False
    assert (pool.params.hnsw_ef, pool.params.acorn, pool.using) == (dense.params.hnsw_ef, dense.params.acorn, "dense")
    assert sent.params.quantization.ignore is True and sent.limit == dense.limit


def test_the_access_filter_stays_on_the_request() -> None:
    dense, _ = _legs()
    sent = rescored_once(dense, BITS2, 12)
    assert isinstance(sent.filter, Filter) and sent.filter == dense.filter


def test_a_shallow_search_keeps_the_floor() -> None:
    dense, _ = _legs(limit=5)
    assert rescored_once(dense, BITS2, 40).prefetch[0].limit == MIN_RESCORE_POOL


@pytest.mark.parametrize("segments", [None, 0, 1, RESCORE_POOL_FACTOR])
def test_few_or_unknown_segments_are_searched_as_before(segments: int | None) -> None:
    dense, _ = _legs()
    assert rescored_once(dense, BITS2, segments) is dense


@pytest.mark.parametrize("quantization", [
    None,
    DenseQuantization(QuantizationType.NONE),
    DenseQuantization(QuantizationType.PRODUCT),
    DenseQuantization(QuantizationType.BINARY),
    DenseQuantization(QuantizationType.BINARY, binary_encoding=BinaryEncoding.TWO_BITS),
    DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS1),
    DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS4),
])
def test_a_copy_too_coarse_or_never_rescored_is_searched_as_before(quantization: DenseQuantization | None) -> None:
    dense, _ = _legs(quantization)
    assert rescored_once(dense, quantization, 40) is dense


def test_the_keyword_leg_and_an_exact_search_are_left_alone() -> None:
    _, sparse = _legs()
    exact, _ = _legs(exact=True)
    assert rescored_once(sparse, BITS2, 40) is sparse and rescored_once(exact, BITS2, 40) is exact


def _service(segments: int, *answers: list) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    svc.client = AsyncMock()
    svc.client.info.return_value = MagicMock(version="1.20.2")
    turbo = MagicMock(spec=["turbo"])
    turbo.turbo = MagicMock(bits="bits2", memory=None, always_ram=True)
    config = MagicMock(quantization_config=turbo)
    config.params.vectors = {"dense": MagicMock(quantization_config=None)}
    svc.client.get_collection.return_value = MagicMock(config=config, segments_count=segments)
    svc.client.query_batch_points.side_effect = [[MagicMock(points=points)] for points in answers]
    return svc


async def test_a_search_sends_the_pool_and_reads_the_segments_with_the_quantization() -> None:
    svc = _service(12, [MagicMock(id="a", score=0.9)])
    await svc.query_nearest_points("records", [HybridSearchRequest(dense_query=[0.1], limit=50, with_payload=False)])
    (leg,) = svc.client.query_batch_points.await_args.kwargs["requests"]
    assert leg.prefetch and svc.client.get_collection.await_count == 1


async def test_a_deeper_read_of_a_tie_widens_the_pool_too() -> None:
    tied = [MagicMock(id=f"{i:04d}", score=0.5) for i in range(102)]
    svc = _service(40, tied, [*tied, MagicMock(id="z", score=0.1)])
    await svc.query_nearest_points("records", [HybridSearchRequest(dense_query=[0.1], limit=50, with_payload=False)])
    first, second = (call.kwargs["requests"][0] for call in svc.client.query_batch_points.await_args_list)
    assert second.limit == first.limit * 2 and second.prefetch[0].limit == first.prefetch[0].limit * 2


async def test_forgetting_the_quantization_forgets_the_segments() -> None:
    svc = _service(12, [])
    await svc._dense_quantization("records")
    assert svc._segment_counts() == {"records": 12}
    svc._forget_dense_quantization("records")
    assert svc._segment_counts() == {}


@pytest.mark.parametrize(("indexed", "exact"), [(["metadata.orgId"], False), (["metadata.virtualRecordId"], True), ([], True)])
async def test_the_estimate_is_used_only_where_the_filters_field_is_indexed(indexed: list[str], exact: bool) -> None:
    """Without the index Qdrant guesses from the whole collection, so another org's points would move the answer."""
    svc = _service(1)
    svc.client.get_collection.return_value.payload_schema = dict.fromkeys(indexed, "keyword")
    svc.client.count.return_value = MagicMock(count=7)
    flt = await svc.filter_collection(must={"orgId": "o1"})
    assert await svc.estimate_points("records", flt) == 7
    assert svc.client.count.await_args.kwargs["exact"] is exact
