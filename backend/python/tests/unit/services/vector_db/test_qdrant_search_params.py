"""Qdrant dense-leg search params, tie-stable ordering, and the build-time ef_construct default."""

import asyncio
import json
import logging
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import grpc
import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.http.models import (
    Modifier,
    PointStruct,
    SearchParams,
    SparseVectorParams,
)
from qdrant_client.http.models import SparseVector as QdrantSparseVector

pytest.importorskip("qdrant_client", reason="qdrant_client not installed")

from app.services.permissions.scope_fields import (
    SCOPE_GENERATION_FIELD,
    SCOPE_STAMP_FIELD,
    SCOPE_VERSION_FIELD,
)
from app.services.vector_db.errors import ServerVersionUnknown
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HNSWConfig,
    HybridSearchRequest,
    SparseVector,
)
from app.services.vector_db.qdrant import qdrant as qdrant_module
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.qdrant.utils import (
    ACORN_MAX_SELECTIVITY,
    ACORN_MIN_SERVER,
    DEFAULT_HNSW_EF,
    DEFAULT_OVERSAMPLING,
    QDRANT_HNSW_EF_ENV,
    QDRANT_OVERSAMPLING_ENV,
    TIE_MARGIN,
    QdrantUtils,
    dense_search_params,
)
from tests.support.log_capture import logged_line

pytestmark = pytest.mark.skipif(
    isinstance(__import__("sys").modules.get("qdrant_client"), MagicMock),
    reason="qdrant_client is a test stub",
)


def _params(monkeypatch, **env) -> SearchParams:
    for name in (QDRANT_HNSW_EF_ENV, QDRANT_OVERSAMPLING_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return dense_search_params()


def test_defaults(monkeypatch) -> None:
    p = _params(monkeypatch)
    assert p.hnsw_ef == DEFAULT_HNSW_EF
    assert p.quantization.rescore is True
    assert p.quantization.oversampling == DEFAULT_OVERSAMPLING


def test_env_overrides(monkeypatch) -> None:
    p = _params(monkeypatch, **{QDRANT_HNSW_EF_ENV: "128", QDRANT_OVERSAMPLING_ENV: "2"})
    assert (p.hnsw_ef, p.quantization.oversampling) == (128, 2.0)


def test_ef_zero_leaves_the_collection_default(monkeypatch) -> None:
    assert _params(monkeypatch, **{QDRANT_HNSW_EF_ENV: "0"}).hnsw_ef is None


@pytest.mark.parametrize("bad", ["fast", "-5", "0.5", "", "nan", "inf", "-inf", "99999"])
def test_bad_values_fall_back(monkeypatch, bad) -> None:
    p = _params(monkeypatch, **{QDRANT_HNSW_EF_ENV: bad, QDRANT_OVERSAMPLING_ENV: bad})
    assert p.hnsw_ef in (DEFAULT_HNSW_EF, None) and p.quantization.oversampling == DEFAULT_OVERSAMPLING


def test_params_ride_on_the_dense_leg_only(monkeypatch) -> None:
    _params(monkeypatch)
    dense, sparse = QdrantUtils.search_request_to_qdrant(
        HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=20)
    )
    assert dense.params.hnsw_ef == DEFAULT_HNSW_EF and sparse.params is None
    # Each leg reads its fusion depth (limit * 2) and a margin for ties at the cut.
    assert dense.limit == sparse.limit == 40 + TIE_MARGIN


def test_a_request_with_no_dense_query_is_ranked_by_its_sparse_leg_alone() -> None:
    """A search whose dense vector did not come in time sends its sparse vector alone: one leg, on the sparse vectors."""
    (leg,) = QdrantUtils.search_request_to_qdrant(
        HybridSearchRequest(dense_query=None, sparse_query=SparseVector(indices=[1, 4], values=[1.0, 0.5]), limit=10)
    )
    assert leg.using == "sparse" and list(leg.query.nearest.indices) == [1, 4]


def _point(pid: str, score: float) -> MagicMock:
    return MagicMock(id=pid, score=score, payload={})


def test_stable_ties_breaks_ties_by_id_whatever_the_arrival_order() -> None:
    a = [_point("c", 0.9), _point("b", 0.5), _point("a", 0.5)]
    b = [_point("c", 0.9), _point("a", 0.5), _point("b", 0.5)]
    assert [p.id for p in QdrantUtils.stable_ties(a)] == [p.id for p in QdrantUtils.stable_ties(b)] == ["c", "a", "b"]


def test_stable_ties_keeps_qdrants_order_for_a_distance_metric() -> None:
    # Euclid: smaller is nearer, and Qdrant sends the nearest first. That order stays.
    leg = [_point("near", 0.1), _point("b", 0.5), _point("a", 0.5), _point("far", 0.9)]
    assert [p.id for p in QdrantUtils.stable_ties(leg)] == ["near", "a", "b", "far"]


def _service(*leg_answers: list, stored: list[str] | None = None) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    svc.client = AsyncMock()
    svc.client.query_batch_points.return_value = [MagicMock(points=points) for points in leg_answers]
    ids = stored if stored is not None else sorted({str(p.id) for points in leg_answers for p in points})
    svc.client.retrieve.return_value = [MagicMock(id=i, payload={"page_content": i}) for i in ids]
    return svc


@pytest.mark.asyncio
async def test_query_nearest_points_returns_the_requested_depth_in_stable_order() -> None:
    svc = _service([_point("b", 0.5), _point("a", 0.5), _point("z", 0.1)])
    out = await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=2)])
    assert [r.id for r in out[0]] == ["a", "b"]
    assert [r.payload for r in out[0]] == [{"page_content": "a"}, {"page_content": "b"}]


_DENSE = [_point("x", 0.9), _point("p", 0.8), _point("q", 0.8), _point("y", 0.7)]
_SPARSE = [_point("y", 7.0), _point("q", 6.0), _point("x", 5.0), _point("p", 4.0)]


@pytest.mark.asyncio
async def test_a_tie_inside_a_leg_gives_the_same_points_and_scores_whatever_order_qdrant_sends() -> None:
    """p and q tie in the dense leg. Qdrant sends tied points in either order; fused
    on its server, the order a tie came in moved the point a place and changed its
    score. Fused here, both arrival orders give the same answer."""
    request = HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=4)
    swapped = [_DENSE[0], _DENSE[2], _DENSE[1], _DENSE[3]]
    one = await _service(_DENSE, _SPARSE).query_nearest_points("col", [request])
    two = await _service(swapped, _SPARSE).query_nearest_points("col", [request])
    assert [(r.id, r.score) for r in one[0]] == [(r.id, r.score) for r in two[0]]


@pytest.mark.asyncio
async def test_fused_scores_are_qdrants_rrf_scores() -> None:
    request = HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=4)
    out = await _service(_DENSE, _SPARSE).query_nearest_points("col", [request])
    # 1 / (2 + index), summed over the legs; dense leg in (-score, id) order: x, p, q, y.
    expected = {
        "x": 1 / 2 + 1 / 4, "p": 1 / 3 + 1 / 5, "q": 1 / 4 + 1 / 3, "y": 1 / 5 + 1 / 2,
    }
    assert {r.id: r.score for r in out[0]} == pytest.approx(expected)
    assert [r.id for r in out[0]] == ["x", "y", "q", "p"]


@pytest.mark.asyncio
async def test_each_leg_is_cut_at_its_fusion_depth_before_fusing() -> None:
    # limit 1: each leg fuses its best 2; the margin's extra point must not score.
    dense = [_point("a", 0.9), _point("b", 0.8), _point("c", 0.7)]
    sparse = [_point("c", 9.0), _point("d", 8.0), _point("a", 7.0)]
    request = HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=1)
    out = await _service(dense, sparse).query_nearest_points("col", [request])
    # a: first in dense (1/2), third in sparse and past its depth of 2. c: past dense's
    # depth, first in sparse (1/2). They tie at 1/2 and the tie goes by id.
    assert [(r.id, r.score) for r in out[0]] == [("a", 0.5)]


@pytest.mark.asyncio
async def test_several_requests_share_one_search_and_one_payload_read() -> None:
    svc = _service([_point("a", 0.9)], [_point("b", 0.9)], [_point("c", 0.9)])
    out = await svc.query_nearest_points("col", [
        HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=2),
        HybridSearchRequest(dense_query=[0.2], limit=2),
    ])
    assert [[r.id for r in rs] for rs in out] == [["a", "b"], ["c"]]
    assert svc.client.query_batch_points.await_count == 1
    assert svc.client.retrieve.await_count == 1
    assert svc.client.retrieve.call_args.kwargs["ids"] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_an_l2_leg_ranks_its_nearest_point_first() -> None:
    svc = _service([_point("near", 0.1), _point("mid", 0.4), _point("far", 0.9)])
    out = await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=3)])
    assert [r.id for r in out[0]] == ["near", "mid", "far"]


class _TiedLeg:
    """A leg where every point ties: Qdrant returns `limit` of them, from a subset it picks."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.limits: list[int] = []

    async def __call__(self, collection_name: str, requests: list) -> list:
        self.limits.extend(r.limit for r in requests)
        return [MagicMock(points=[_point(i, 0.5) for i in self.order[: r.limit]]) for r in requests]


@pytest.mark.asyncio
async def test_a_tie_past_the_margin_is_read_until_it_ends_so_any_subset_gives_one_answer() -> None:
    """limit 1: the leg fuses its best 2 and asks for 4. Five points tie, so the four
    returned are Qdrant's pick; two calls picking different four must still agree."""
    answers = []
    for order in (["a", "b", "c", "d", "e"], ["e", "d", "c", "b", "a"], ["b", "c", "d", "e", "a"]):
        svc = _service()
        leg = _TiedLeg(order)
        svc.client.query_batch_points = AsyncMock(side_effect=leg.__call__)
        svc.client.retrieve.side_effect = lambda **kw: [MagicMock(id=i, payload={}) for i in kw["ids"]]
        out = await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=1)])
        answers.append([(r.id, r.score) for r in out[0]])
        assert leg.limits == [4, 8]  # read again, deeper, once the tie ran past the answer
    assert answers[0] == answers[1] == answers[2] == [("a", 0.5)]


@pytest.mark.asyncio
async def test_a_tie_larger_than_the_cap_stops_at_the_cap() -> None:
    from app.services.vector_db.fusion import MAX_TIE_READ

    svc = _service()
    leg = _TiedLeg([f"p{i:05d}" for i in range(MAX_TIE_READ * 2)])
    svc.client.query_batch_points = AsyncMock(side_effect=leg.__call__)
    svc.client.retrieve.side_effect = lambda **kw: [MagicMock(id=i, payload={}) for i in kw["ids"]]
    await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=1)])
    assert leg.limits == [4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096]


@pytest.mark.asyncio
async def test_a_tie_that_ends_inside_the_answer_is_not_read_again() -> None:
    svc = _service()
    svc.client.query_batch_points = AsyncMock(
        side_effect=lambda collection_name, requests: [
            MagicMock(points=[_point("a", 0.9), _point("b", 0.5), _point("c", 0.5), _point("d", 0.1)]) for _ in requests
        ]
    )
    svc.client.retrieve.side_effect = lambda **kw: [MagicMock(id=i, payload={}) for i in kw["ids"]]
    await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=1)])
    assert svc.client.query_batch_points.await_count == 1


@pytest.mark.asyncio
async def test_a_point_deleted_before_its_payload_is_read_is_left_out() -> None:
    svc = _service([_point("a", 0.9), _point("b", 0.8)], stored=["b"])
    out = await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=2)])
    assert [r.id for r in out[0]] == ["b"]


@pytest.mark.asyncio
async def test_without_payloads_nothing_is_read_back() -> None:
    svc = _service([_point("a", 0.9)])
    out = await svc.query_nearest_points("col", [HybridSearchRequest(dense_query=[0.1], limit=2, with_payload=False)])
    assert [(r.id, r.payload) for r in out[0]] == [("a", {})]
    svc.client.retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_named_payload_fields_are_the_ones_read_back() -> None:
    svc = _service([_point("a", 0.9)])
    await svc.query_nearest_points(
        "col", [HybridSearchRequest(dense_query=[0.1], limit=2, with_payload=["page_content", "metadata"])],
    )
    assert svc.client.retrieve.call_args.kwargs["with_payload"] == ["page_content", "metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("env,explicit,expected", [(None, None, 256), ("128", None, 128), ("128", 64, 64)])
async def test_ef_construct_default_env_and_explicit(monkeypatch, env, explicit, expected) -> None:
    monkeypatch.delenv(qdrant_module.QDRANT_HNSW_EF_CONSTRUCT_ENV, raising=False)
    if env:
        monkeypatch.setenv(qdrant_module.QDRANT_HNSW_EF_CONSTRUCT_ENV, env)
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    svc.client = AsyncMock()
    cfg = CollectionConfig(hnsw=HNSWConfig(ef_construct=explicit) if explicit else None)
    await svc.create_collection("c", cfg)
    assert svc.client.create_collection.call_args.kwargs["hnsw_config"].ef_construct == expected


@pytest.mark.parametrize("bad", ["nan", "inf", "5", "0.9", "x"])
def test_oversampling_rejects_non_finite_and_out_of_range(monkeypatch, bad) -> None:
    assert _params(monkeypatch, **{QDRANT_OVERSAMPLING_ENV: bad}).quantization.oversampling == DEFAULT_OVERSAMPLING


@pytest.mark.parametrize("bad", ["4097", "-1", "nan", "inf"])
def test_ef_out_of_range_falls_back(monkeypatch, bad) -> None:
    assert _params(monkeypatch, **{QDRANT_HNSW_EF_ENV: bad}).hnsw_ef == DEFAULT_HNSW_EF


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["3", "99999", "nan", "inf", "x"])
async def test_ef_construct_bad_values_fall_back(monkeypatch, bad) -> None:
    monkeypatch.setenv(qdrant_module.QDRANT_HNSW_EF_CONSTRUCT_ENV, bad)
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    svc.client = AsyncMock()
    await svc.create_collection("c", CollectionConfig())
    assert svc.client.create_collection.call_args.kwargs["hnsw_config"].ef_construct == 256


def test_acorn_params_when_the_server_takes_them(monkeypatch) -> None:
    for name in (QDRANT_HNSW_EF_ENV, QDRANT_OVERSAMPLING_ENV):
        monkeypatch.delenv(name, raising=False)
    p = dense_search_params(acorn=True)
    assert p.acorn is not None and p.acorn.enable is True and p.acorn.max_selectivity == ACORN_MAX_SELECTIVITY == 0.7
    assert (p.hnsw_ef, p.quantization.oversampling) == (DEFAULT_HNSW_EF, DEFAULT_OVERSAMPLING)
    assert dense_search_params().acorn is None


def _versioned(version: str | None, legs: int = 1) -> QdrantService:
    svc = _service(*([_point("a", 0.9)] for _ in range(legs)))
    if version is None:
        svc.client.info.side_effect = ConnectionError("down")
    else:
        svc.client.info.return_value = MagicMock(version=version)
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,sent",
    [("1.15.9", False), ("v1.15.0", False), ("1.16.0", True), ("1.16.3", True), ("1.20.2", True), (None, False)],
)
async def test_acorn_rides_on_the_dense_leg_only_from_1_16(version, sent) -> None:
    assert ACORN_MIN_SERVER == (1, 16, 0)
    svc = _versioned(version, legs=2)
    request = HybridSearchRequest(dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=1)
    await svc.query_nearest_points("c", [request])
    dense, sparse = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert (dense.params.acorn is not None) is sent and sparse.params is None
    if sent:
        assert dense.params.acorn.enable is True and dense.params.acorn.max_selectivity == ACORN_MAX_SELECTIVITY


@pytest.mark.asyncio
async def test_the_server_version_is_read_once_not_per_search() -> None:
    svc = _versioned("1.20.2")
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    for _ in range(5):
        await svc.query_nearest_points("c", [request])
    assert svc.client.info.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version,shown", [("1.15.2", "1.15.2"), (None, "unknown")])
async def test_a_server_without_acorn_is_logged_once(caplog, version, shown) -> None:
    svc = _versioned(version)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    with caplog.at_level(logging.INFO, logger="qdrant_service"):
        for _ in range(3):
            await svc.query_nearest_points("c", [request])
    line = logged_line(caplog.records, logging.WARNING, "vector_db.qdrant.acorn_off")
    assert line.server_version == shown and line.min_server_version == "1.16.0"


@pytest.mark.asyncio
async def test_connect_reads_the_version_so_the_old_server_is_logged_at_startup(monkeypatch, caplog) -> None:
    client = AsyncMock()
    client.info.return_value = MagicMock(version="1.15.0")
    monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", MagicMock(return_value=client))
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    with caplog.at_level(logging.INFO, logger="qdrant_service"):
        await svc.connect()
    assert logged_line(caplog.records, logging.WARNING, "vector_db.qdrant.acorn_off").server_version == "1.15.0"
    assert client.info.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "garbage", ""])
async def test_an_unreadable_version_is_not_read_again_on_every_search(version) -> None:
    svc = _versioned(version)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    for _ in range(5):
        await svc.query_nearest_points("c", [request])
    assert svc.client.info.await_count == 1
    (dense,) = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert dense.params.acorn is None


@pytest.mark.asyncio
async def test_an_unreadable_version_is_read_again_after_the_backoff(monkeypatch) -> None:
    svc = _versioned(None)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    await svc.query_nearest_points("c", [request])
    svc.client.info.side_effect = None
    svc.client.info.return_value = MagicMock(version="1.20.2")
    now = qdrant_module.time.monotonic()
    monkeypatch.setattr(qdrant_module.time, "monotonic", lambda: now + qdrant_module._SERVER_VERSION_RETRY_SECONDS + 1)
    await svc.query_nearest_points("c", [request])
    (dense,) = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert dense.params.acorn is not None and svc.client.info.await_count == 2


@pytest.mark.asyncio
async def test_acorn_turning_on_after_an_unknown_version_is_logged_once(monkeypatch, caplog) -> None:
    svc = _versioned(None)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    with caplog.at_level(logging.INFO, logger="qdrant_service"):
        await svc.query_nearest_points("c", [request])
        svc.client.info.side_effect = None
        svc.client.info.return_value = MagicMock(version="1.20.2")
        svc._version_expires_at = 0.0
        for _ in range(3):
            await svc.query_nearest_points("c", [request])
    line = logged_line(caplog.records, logging.INFO, "vector_db.qdrant.acorn_on")
    assert line.server_version == "1.20.2"


def _hanging_info(svc_or_client) -> list[int]:
    """Make ``info()`` hang until cancelled; returns a counter of calls."""
    calls = [0]

    async def info() -> None:
        calls[0] += 1
        await asyncio.sleep(3600)

    svc_or_client.info.side_effect = info
    return calls


@pytest.mark.asyncio
async def test_a_hanging_version_read_does_not_hold_the_search(monkeypatch) -> None:
    monkeypatch.setattr(qdrant_module, "_SERVER_VERSION_READ_TIMEOUT_SECONDS", 0.05)
    svc = _service([_point("a", 0.9)])
    calls = _hanging_info(svc.client)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    await asyncio.wait_for(svc.query_nearest_points("c", [request]), timeout=2)
    (dense,) = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert dense.params.acorn is None
    # The timed-out read backs off like a failed one: the next search does not wait on it again.
    await asyncio.wait_for(svc.query_nearest_points("c", [request]), timeout=2)
    assert calls[0] == 1


@pytest.mark.asyncio
async def test_a_version_read_cancelled_by_the_callers_deadline_still_backs_off() -> None:
    svc = _service([_point("a", 0.9)])
    calls = _hanging_info(svc.client)
    request = HybridSearchRequest(dense_query=[0.1], limit=1)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(svc.query_nearest_points("c", [request]), timeout=0.05)
    await asyncio.wait_for(svc.query_nearest_points("c", [request]), timeout=2)
    assert calls[0] == 1
    (dense,) = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert dense.params.acorn is None


@pytest.mark.asyncio
async def test_connect_is_not_held_by_a_hanging_version_read(monkeypatch, caplog) -> None:
    monkeypatch.setattr(qdrant_module, "_SERVER_VERSION_READ_TIMEOUT_SECONDS", 0.05)
    client = AsyncMock()
    _hanging_info(client)
    monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", MagicMock(return_value=client))
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k"))
    with caplog.at_level(logging.INFO, logger="qdrant_service"):
        await asyncio.wait_for(svc.connect(), timeout=2)
    assert logged_line(caplog.records, logging.WARNING, "vector_db.qdrant.acorn_off").server_version == "unknown"


def _scoped_request(ids: list[str]) -> HybridSearchRequest:
    return HybridSearchRequest(
        dense_query=[0.1], sparse_query=SparseVector(indices=[1], values=[1.0]), limit=1,
        filter=FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", values=ids)]),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("version,sent", [("1.18.9", False), ("1.19.0", True), ("1.20.2", True)])
async def test_term_rarity_is_counted_over_the_filter_from_1_19(version, sent) -> None:
    svc = _versioned(version, legs=2)
    await svc.query_nearest_points("c", [_scoped_request(["a"])])
    _dense, sparse = svc.client.query_batch_points.call_args.kwargs["requests"]
    if sent:
        assert sparse.filter is not None and sparse.params.idf.corpus == sparse.filter
    else:
        assert sparse.params is None


@pytest.mark.asyncio
async def test_a_filtered_sparse_search_refuses_when_the_version_is_unknown() -> None:
    # Scoring a filtered sparse leg without the scoped corpus would count term rarity over the whole collection,
    # so a record outside the filter could move a readable hit's score; refuse (retryable) rather than leak.
    svc = _versioned(None, legs=2)
    with pytest.raises(ServerVersionUnknown):
        await svc.query_nearest_points("c", [_scoped_request(["a"])])


def test_scoped_idf_corpus_counts_only_established_read_points_not_deferred_candidates() -> None:
    # A deferring scope admits undecided points for a later graph check, so retrieval keeps them; but the IDF
    # corpus must count term rarity only over points whose read access the stamps establish (defer=False),
    # or a point the graph later hides could move a readable hit's score.
    scope = ScopeFilter(current=frozenset({"c1"}), readable_groups=frozenset({"g1"}), version=1, generation=1, defer=True)
    deferred = HybridSearchRequest(sparse_query=SparseVector(indices=[1], values=[1.0]), limit=1, scope_filter=scope)
    established = HybridSearchRequest(sparse_query=SparseVector(indices=[1], values=[1.0]), limit=1,
                                     scope_filter=replace(scope, defer=False))
    (d_sparse,) = QdrantUtils.search_request_to_qdrant(deferred, scoped_idf=True)
    (e_sparse,) = QdrantUtils.search_request_to_qdrant(established, scoped_idf=True)
    assert d_sparse.filter != e_sparse.filter                      # retrieval admits more under defer
    assert d_sparse.params.idf.corpus == e_sparse.filter           # but the corpus is the established-read set
    assert d_sparse.params.idf.corpus != d_sparse.filter


def test_condition_values_counts_nested_should_mustnot_and_excluded_lists() -> None:
    from qdrant_client.http.models import FieldCondition, Filter, MatchAny, MatchExcept
    nested = Filter(
        should=[FieldCondition(key="g", match=MatchAny(any=["a", "b", "c"]))],
        must_not=[FieldCondition(key="x", match=MatchExcept(**{"except": ["d", "e"]}))],
    )
    # The old counter read only direct ``must``/``match.any`` and returned 0 here.
    assert qdrant_module._condition_values(Filter(must=[nested])) == 5


@pytest.mark.asyncio
async def test_legs_too_long_for_one_request_are_sent_apart(monkeypatch) -> None:
    svc = _versioned("1.20.2", legs=2)
    together = await svc.query_nearest_points("c", [_scoped_request(["a", "b"])])
    assert svc.client.query_batch_points.await_count == 1

    # Two ids: once in the dense leg, twice in the sparse one (its filter and its IDF corpus).
    monkeypatch.setattr(qdrant_module, "_MAX_BATCH_FILTER_VALUES", 5)
    svc = _versioned("1.20.2", legs=2)
    by_leg = {leg: svc.client.query_batch_points.return_value[i:i + 1] for i, leg in enumerate(("dense", "sparse"))}
    svc.client.query_batch_points = AsyncMock(side_effect=lambda *, collection_name, requests: by_leg[requests[0].using])
    assert await svc.query_nearest_points("c", [_scoped_request(["a", "b"])]) == together
    assert svc.client.query_batch_points.await_count == 2


@pytest.mark.asyncio
async def test_a_release_never_read_is_asked_for_again_by_the_next_filtered_sparse_search() -> None:
    svc = _versioned(None, legs=2)
    with pytest.raises(ServerVersionUnknown):
        await svc.query_nearest_points("c", [_scoped_request(["a"])])
    svc.client.info.side_effect = None
    svc.client.info.return_value = MagicMock(version="1.20.2")
    await svc.query_nearest_points("c", [_scoped_request(["a"])])  # not held back by the failed read's backoff
    _dense, sparse = svc.client.query_batch_points.call_args.kwargs["requests"]
    assert sparse.params.idf.corpus == sparse.filter


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_off", [False, True], ids=["a leg fails", "the search is cut off"])
async def test_no_leg_sent_apart_outlives_its_search(monkeypatch, cut_off) -> None:
    monkeypatch.setattr(qdrant_module, "_MAX_BATCH_FILTER_VALUES", 1)
    svc = _versioned("1.20.2", legs=2)
    sent, ended = asyncio.Event(), []

    async def answer(*, collection_name: str, requests: list) -> list:
        if requests[0].using == "sparse":
            sent.set()
            if not cut_off:
                raise ConnectionError("reset")
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(requests[0].using)

    svc.client.query_batch_points = answer
    search = asyncio.ensure_future(svc.query_nearest_points("c", [_scoped_request(["a", "b"])]))
    await sent.wait()
    if cut_off:
        search.cancel()
    with pytest.raises(asyncio.CancelledError if cut_off else ConnectionError):
        await asyncio.wait_for(search, timeout=2)
    assert sorted(ended) == (["dense", "sparse"] if cut_off else ["dense"])


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [True, False], ids=["corpus sent", "corpus not sent"])
async def test_a_candidate_the_access_check_drops_does_not_move_the_readable_hits(scoped) -> None:
    """Points with no stamp pass a deferring scope and are left to the access check. Twelve the reader may not open hold one
    of the two query words: with the corpus, the readable hits keep their keyword scores and order; without it they swap."""
    scope = ScopeFilter(
        current=frozenset({"c1"}), readable_groups=frozenset({"g1"}), version=1, generation=1, defer=True,
    )
    stamp = {"connectorIds": ["c1"], "recordGroupIds": ["g1"], SCOPE_STAMP_FIELD: "container",
             SCOPE_VERSION_FIELD: 1, SCOPE_GENERATION_FIELD: 1}
    readable = [(1, [1], stamp), (2, [2], stamp), (3, [2], stamp), (4, [3], stamp), (5, [3], stamp)]
    unreadable = [(i, [1], {}) for i in range(10, 22)]

    async def keyword_leg(points: list) -> list[tuple[int, float]]:
        client = AsyncQdrantClient(location=":memory:")
        await client.create_collection("c", sparse_vectors_config={"sparse": SparseVectorParams(modifier=Modifier.IDF)})
        await client.upsert("c", [
            PointStruct(id=i, vector={"sparse": QdrantSparseVector(indices=terms, values=[1.0] * len(terms))}, payload=payload)
            for i, terms, payload in points
        ])
        (leg,) = QdrantUtils.search_request_to_qdrant(
            HybridSearchRequest(sparse_query=SparseVector(indices=[1, 2], values=[1.0, 1.0]), limit=20, scope_filter=scope),
            scoped_idf=scoped,
        )
        (answer,) = await client.query_batch_points("c", [leg])
        return [(p.id, p.score) for p in answer.points]

    alone = await keyword_leg(readable)
    beside = await keyword_leg(readable + unreadable)
    assert len(beside) == len(alone) + len(unreadable)  # retrieval still returns them, for the access check
    left = [hit for hit in beside if hit[0] < 10]
    assert alone[0][0] == 1
    assert (left == alone) is scoped and (left[0][0] == 1) is scoped


_NO_MODIFIER = (
    "Wrong input: search param `idf` requires a sparse vector with the `idf` modifier, which vector \"sparse\" is not"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [
    UnexpectedResponse(400, "", json.dumps({"status": {"error": _NO_MODIFIER}}).encode(), httpx.Headers()),
    grpc.aio.AioRpcError(grpc.StatusCode.INVALID_ARGUMENT, grpc.aio.Metadata(), grpc.aio.Metadata(), details=_NO_MODIFIER),
], ids=["rest", "grpc"])
async def test_a_collection_that_counts_no_idf_yet_is_searched_without_a_corpus(refusal) -> None:
    svc = _versioned("1.20.2", legs=2)
    answer = svc.client.query_batch_points.return_value
    svc.client.query_batch_points = AsyncMock(side_effect=[refusal, answer])
    (hits,) = await svc.query_nearest_points("c", [_scoped_request(["a"])])
    assert hits
    first, second = (call.kwargs["requests"][1] for call in svc.client.query_batch_points.call_args_list)
    assert first.params.idf.corpus == first.filter == second.filter
    assert second.params is None


@pytest.mark.asyncio
async def test_any_other_refusal_of_a_scoped_search_is_not_searched_without_its_corpus() -> None:
    svc = _versioned("1.20.2", legs=2)
    svc.client.query_batch_points = AsyncMock(side_effect=UnexpectedResponse(400, "", b"Wrong input: bad filter", httpx.Headers()))
    with pytest.raises(UnexpectedResponse):
        await svc.query_nearest_points("c", [_scoped_request(["a"])])
    assert svc.client.query_batch_points.await_count == 1
