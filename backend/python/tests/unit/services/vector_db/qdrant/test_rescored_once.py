"""The dense leg re-scores one pool for the collection instead of one per segment, where that reads less and is as accurate."""

from __future__ import annotations

import asyncio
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
from app.services.vector_db.qdrant import qdrant as provider
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import ONE_POOL_MIN_POINTS, QdrantService
from app.services.vector_db.qdrant.utils import (
    MIN_RESCORE_POOL,
    RESCORE_POOL_FACTOR,
    QdrantUtils,
    rescored_once,
)

INDEXED = dict.fromkeys(("metadata.orgId", "metadata.virtualRecordId", "recordGroupIds"), "keyword")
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
    assert sent.params.quantization.ignore is True and sent.params.exact is True and sent.limit == dense.limit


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


def _service(segments: int, *answers: list, points: int = 1_000_000, admitted: int = 1_000_000) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    svc.client = AsyncMock()
    svc.client.info.return_value = MagicMock(version="1.20.2")
    turbo = MagicMock(spec=["turbo"])
    turbo.turbo = MagicMock(bits="bits2", memory=None, always_ram=True)
    config = MagicMock(quantization_config=turbo)
    config.params.vectors = {"dense": MagicMock(quantization_config=None)}
    svc.client.get_collection.return_value = MagicMock(config=config, segments_count=segments, points_count=points, payload_schema=INDEXED)
    svc.client.count.return_value = MagicMock(count=admitted)
    svc.client.query_batch_points.side_effect = [[MagicMock(points=points)] for points in answers]
    return svc


def _request(flt: FilterExpression | None = None) -> HybridSearchRequest:
    return HybridSearchRequest(dense_query=[0.1], filter=flt, limit=50, with_payload=False)


async def _sent_leg(svc: QdrantService, flt: FilterExpression | None = None) -> object:
    await svc.query_nearest_points("records", [_request(flt)])
    (leg,) = svc.client.query_batch_points.await_args.kwargs["requests"]
    return leg


async def test_a_search_over_many_points_sends_the_pool_and_reads_the_collection_once() -> None:
    svc = _service(12, [MagicMock(id="a", score=0.9)])
    assert (await _sent_leg(svc)).prefetch
    assert svc.client.get_collection.await_count == 1 and svc.client.count.await_count == 0


@pytest.mark.parametrize(("admitted", "pooled"), [(ONE_POOL_MIN_POINTS, True), (ONE_POOL_MIN_POINTS - 1, False)])
async def test_a_filter_is_estimated_once_and_only_a_wide_one_uses_the_pool(admitted: int, pooled: bool) -> None:
    svc = _service(12, [], [], admitted=admitted)
    flt = await svc.filter_collection(must={"orgId": "o1"}, should={"recordGroupIds": ["g1", "g2"]})
    for _ in range(2):
        assert bool((await _sent_leg(svc, flt)).prefetch) is pooled
    assert svc.client.count.await_count == 1
    counted = svc.client.count.await_args.kwargs
    assert counted["exact"] is False and counted["count_filter"] == svc.client.query_batch_points.await_args.kwargs["requests"][0].filter


@pytest.mark.parametrize(("records", "pooled"), [(1, False), (4_998, False), (5_001, True)])
async def test_a_list_of_records_is_told_by_its_length_and_never_estimated(records: int, pooled: bool) -> None:
    svc = _service(12, [])
    flt = await svc.filter_collection(must={"orgId": "o1", "virtualRecordId": [f"v{i}" for i in range(records)]})
    assert bool((await _sent_leg(svc, flt)).prefetch) is pooled
    assert svc.client.count.await_count == 0


async def test_a_filter_too_long_to_estimate_is_searched_as_before() -> None:
    svc = _service(12, [])
    flt = await svc.filter_collection(must={"orgId": "o1"}, should={"recordGroupIds": [f"g{i}" for i in range(5_001)]})
    assert not (await _sent_leg(svc, flt)).prefetch and svc.client.count.await_count == 0


async def test_other_long_lists_do_not_make_a_short_list_of_records_long() -> None:
    svc = _service(12, [])
    groups = [f"g{i}" for i in range(5_000)]
    flt = await svc.filter_collection(must={"orgId": "o1", "virtualRecordId": "v1"}, should={"recordGroupIds": groups})
    assert not (await _sent_leg(svc, flt)).prefetch
    left_out = await svc.filter_collection(must={"orgId": "o1"}, must_not={"virtualRecordId": groups[:4_000]})
    assert await svc._admits_many("records", provider.QdrantUtils.filter_expression_to_qdrant(left_out)) is True  # estimated


async def test_a_filter_on_a_field_without_an_index_is_searched_as_before() -> None:
    svc = _service(12, [])
    svc.client.get_collection.return_value.payload_schema = {"metadata.orgId": "keyword"}
    flt = await svc.filter_collection(must={"orgId": "o1"}, should={"recordGroupIds": ["g1"]})
    assert not (await _sent_leg(svc, flt)).prefetch and svc.client.count.await_count == 0


async def test_a_nested_list_of_records_is_found() -> None:
    svc = _service(12)
    dense, _ = _legs()
    assert await svc._admits_many("records", Filter(must=[dense.filter])) is False
    assert svc.client.count.await_count == 0


async def test_a_failed_or_slow_estimate_searches_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    flt = await _service(1).filter_collection(must={"orgId": "o1"}, should={"recordGroupIds": ["g1"]})
    broken = _service(12, [])
    broken.client.count.side_effect = RuntimeError("down")
    assert not (await _sent_leg(broken, flt)).prefetch

    monkeypatch.setattr(provider, "_ESTIMATE_TIMEOUT_SECONDS", 0.01)
    slow, cut_off = _service(12, []), []

    async def never_answers(**_kwargs: object) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cut_off.append(True)
            raise

    slow.client.count.side_effect = never_answers
    assert not (await _sent_leg(slow, flt)).prefetch and cut_off == [True]


async def test_a_small_collection_is_never_asked() -> None:
    svc = _service(12, [], points=ONE_POOL_MIN_POINTS - 1)
    flt = await svc.filter_collection(must={"orgId": "o1"}, should={"recordGroupIds": ["g1"]})
    assert not (await _sent_leg(svc, flt)).prefetch and svc.client.count.await_count == 0


async def test_a_deeper_read_of_a_tie_widens_the_pool_too() -> None:
    tied = [MagicMock(id=f"{i:04d}", score=0.5) for i in range(102)]
    svc = _service(40, tied, [*tied, MagicMock(id="z", score=0.1)])
    await svc.query_nearest_points("records", [_request()])
    first, second = (call.kwargs["requests"][0] for call in svc.client.query_batch_points.await_args_list)
    assert second.limit == first.limit * 2 and second.prefetch[0].limit == first.prefetch[0].limit * 2


async def test_a_failed_refresh_of_the_quantization_searches_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(12, [], [])
    assert (await _sent_leg(svc)).prefetch
    monkeypatch.setattr(provider, "_QUANTIZATION_CACHE_SECONDS", -1.0)  # what was read has expired
    svc.client.get_collection.side_effect = RuntimeError("down")
    assert not (await _sent_leg(svc)).prefetch


@pytest.mark.parametrize(("shards", "pooled"), [(1, True), (3, False)])
async def test_the_segments_are_counted_per_shard(shards: int, pooled: bool) -> None:
    svc = _service(9, [])
    svc.client.get_collection.return_value.config.params.shard_number = shards
    assert bool((await _sent_leg(svc)).prefetch) is pooled


async def test_forgetting_the_quantization_forgets_the_size() -> None:
    svc = _service(12, [])
    await svc._dense_quantization("records")
    assert svc._collection_sizes() == {"records": (12, 1_000_000, frozenset(INDEXED))}
    svc._forget_dense_quantization("records")
    assert svc._collection_sizes() == {}


@pytest.mark.parametrize(("indexed", "exact"), [(["metadata.orgId"], False), (["metadata.virtualRecordId"], True), ([], True)])
async def test_the_estimate_is_used_only_where_the_filters_field_is_indexed(indexed: list[str], exact: bool) -> None:
    """Without the index Qdrant guesses from the whole collection, so another org's points would move the answer."""
    svc = _service(1)
    svc.client.get_collection.return_value.payload_schema = dict.fromkeys(indexed, "keyword")
    svc.client.count.return_value = MagicMock(count=7)
    flt = await svc.filter_collection(must={"orgId": "o1"})
    assert await svc.estimate_points("records", flt) == 7
    assert svc.client.count.await_args.kwargs["exact"] is exact
