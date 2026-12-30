"""``HybridSearchRequest.exact``: each store scans every point the filter admits instead of walking its approximate index, says how many
points it will scan exactly (``IVectorDBService.exact_search_max_points``), and refuses (``ExactSearchRefused``) rather than answer
approximately. A request without the flag is sent what it was sent before (the golden of ``test_scope_filter_stores``)."""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.vector_db.errors import EXACT_BUSY, ExactSearchRefused
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    MAX_TEXT_EXACT_POINTS,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    SparseVector,
)
from tests.unit.services.vector_db import scope_requests as sr

ORG = sr.ORG
VRIDS = FieldCondition(key="metadata.virtualRecordId", values=["r1", "r2"])


def _exact(**kw: Any) -> HybridSearchRequest:  # noqa: ANN401
    base = HybridSearchRequest(dense_query=sr.DENSE, text_query="checkout latency", limit=5, exact=True,
                               filter=FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG), VRIDS]))
    return dataclasses.replace(base, **kw)


def test_a_request_is_approximate_unless_it_asks() -> None:
    assert HybridSearchRequest().exact is False


def test_the_interface_default_cap_is_the_shared_constant_so_every_store_constructs() -> None:
    assert "exact_search_max_points" not in IVectorDBService.__abstractmethods__
    assert IVectorDBService.exact_search_max_points(object()) == MAX_TEXT_EXACT_POINTS == 40_000  # type: ignore[arg-type]


# ---- Qdrant ----

def test_qdrant_scans_the_dense_leg_exactly_on_full_vectors_and_leaves_the_sparse_leg() -> None:
    from app.services.vector_db.qdrant.utils import QdrantUtils

    req = _exact(text_query=None, sparse_query=SparseVector([3], [1.0]))
    dense, sparse = QdrantUtils.search_request_to_qdrant(req)
    assert dense.params.exact is True and dense.params.quantization.ignore is True
    assert sparse.params is None
    plain = QdrantUtils.search_request_to_qdrant(dataclasses.replace(req, exact=False))[0]
    assert not plain.params.exact


def test_qdrant_scans_up_to_a_hundred_thousand_points() -> None:
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    assert QdrantService(QdrantConfig(host="h", port=6333)).exact_search_max_points() == 100_000


# ---- OpenSearch ----

def _mapping(space: str = "cosinesimil", encoder: bool = True) -> dict:
    method: dict = {"space_type": space, "parameters": {"encoder": {"name": "sq"}} if encoder else {}}
    return {"col": {"mappings": {"properties": {"dense_embedding": {"method": method}}}}}


@pytest.mark.parametrize("encoder", [True, False])
async def test_opensearch_scores_every_filtered_document_with_the_exact_knn_score(encoder: bool) -> None:
    svc, client = sr._opensearch()
    client.indices.get_mapping = AsyncMock(return_value=_mapping("cosinesimil", encoder))
    await svc.query_nearest_points("col", [_exact()])
    bodies = [c.kwargs["body"] for c in client.search.await_args_list]
    [lexical, dense] = sorted((b for b in bodies if "script_score" in b["query"]), key=lambda b: b["query"]["script_score"]["script"]["source"] == "knn_score")
    script = dense["query"]["script_score"]
    assert script["script"]["source"] == "knn_score" and script["script"]["params"]["space_type"] == "cosinesimil"
    assert script["query"]["bool"]["filter"], "the exact scan runs over the filter's documents only"
    assert "rescore" not in dense and not [b for b in bodies if "knn" in b["query"]]
    assert len(bodies) == 2 and "termFreq" in lexical["query"]["script_score"]["script"]["source"]


async def test_opensearch_without_the_flag_keeps_the_knn_leg() -> None:
    svc, client = sr._opensearch()
    client.indices.get_mapping = AsyncMock(return_value=_mapping())
    await svc.query_nearest_points("col", [_exact(exact=False)])
    assert not [c for c in client.search.await_args_list if "knn_score" in str(c.kwargs["body"]["query"].get("script_score"))]
    assert [c for c in client.search.await_args_list if "knn" in c.kwargs["body"]["query"]]


@pytest.mark.parametrize("request_filter", [{"terms": {"metadata.virtualRecordId": ["r1"]}}, None])
def test_the_opensearch_exact_dense_leg_reads_only_documents_that_hold_a_vector(request_filter: dict | None) -> None:
    from app.services.vector_db.opensearch.utils import OpenSearchUtils

    knn: dict[str, Any] = {"vector": [0.1, 0.2], "k": 5, **({"filter": request_filter} if request_filter else {})}
    body = {"query": {"hybrid": {"queries": [{"match": {"page_content": "x"}}, {"knn": {"dense_embedding": knn}}]}}}
    _, dense = OpenSearchUtils.leg_bodies(body, 5, exact_space="cosinesimil")
    admitted = dense["query"]["script_score"]["query"]
    # The k-NN leg never returns a document without the field; the exact leg admits the same set, whatever the plug-in
    # would score a missing vector as.
    assert admitted == {"bool": {"filter": [*([request_filter] if request_filter else []),
                                            {"exists": {"field": "dense_embedding"}}]}}


async def test_opensearch_refuses_as_busy_an_exact_reply_that_timed_out() -> None:
    svc, client = sr._opensearch()
    client.indices.get_mapping = AsyncMock(return_value=_mapping())
    client.search = AsyncMock(return_value={"timed_out": True, "_shards": {"failed": 0}, "hits": {"hits": []}})
    with pytest.raises(ExactSearchRefused) as refused:
        await svc.query_nearest_points("col", [_exact()])
    assert refused.value.reason == EXACT_BUSY


async def test_opensearch_marks_an_approximate_reply_that_timed_out_partial() -> None:
    svc, client = sr._opensearch()
    client.indices.get_mapping = AsyncMock(return_value=_mapping())
    hit = {"_id": "p1", "_score": 1.0, "_source": {"page_content": "x", "metadata": {"virtualRecordId": "r1"}}}
    client.search = AsyncMock(return_value={"timed_out": True, "_shards": {"failed": 0}, "hits": {"hits": [hit]}})
    [found] = await svc.query_nearest_points("col", [_exact(exact=False)])
    assert found and all(p.degraded == "partial" for p in found)


def test_opensearch_scans_up_to_the_default() -> None:
    svc, _ = sr._opensearch()
    assert svc.exact_search_max_points() == MAX_TEXT_EXACT_POINTS


# ---- Redis ----

async def test_redis_asks_the_knn_leg_for_brute_force_over_the_filtered_set() -> None:
    sent = await sr.captured("redis", [_exact()])
    knn = [c[2] for c in sent if c[0] == "FT.SEARCH" and "KNN" in c[2]]
    assert knn and all("HYBRID_POLICY ADHOC_BF" in q for q in knn)
    plain = await sr.captured("redis", [_exact(exact=False)])
    assert not [c for c in plain if c[0] == "FT.SEARCH" and "HYBRID_POLICY" in c[2]]


def test_redis_scans_up_to_twenty_thousand_points() -> None:
    from app.services.vector_db.redis.config import RedisVectorConfig
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    assert RedisVectorService(RedisVectorConfig(host="h", port=6379)).exact_search_max_points() == 20_000


# ---- pgvector ----

def _sizing(n: int, *, capped: bool = False, own_leaf: bool = False) -> Any:  # noqa: ANN401
    from app.services.vector_db.pgvector import dense

    return dense.Sizing(n_hat=n, capped=capped, own_leaf=own_leaf, leaf_rows=10 * n + 1)


@pytest.mark.parametrize(("n", "tier"), [(10, "e0"), (40_000, "e0"), (40_001, "e0x"), (160_000, "e0x")])
@pytest.mark.parametrize("own_leaf", [False, True])
def test_pgvector_exact_forces_an_exact_tier_wherever_the_org_lives(n: int, tier: str, own_leaf: bool) -> None:
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    assert dense.choose(_sizing(n, own_leaf=own_leaf), 50, Tuning(), exact=True).tier.value == tier


@pytest.mark.parametrize("sizing", [_sizing(160_001), _sizing(1_000, capped=True)])
def test_pgvector_refuses_an_exact_search_it_cannot_scan(sizing: Any) -> None:  # noqa: ANN401
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    with pytest.raises(ExactSearchRefused):
        dense.choose(sizing, 50, Tuning(), exact=True)


def test_pgvector_reads_its_cap_from_its_exact_scan_ceiling() -> None:
    from app.services.vector_db.pgvector.pgvector import PgVectorService
    from app.services.vector_db.pgvector.tuning import Tuning

    svc = PgVectorService.__new__(PgVectorService)
    svc._cfg = type("Cfg", (), {"search": Tuning()})()
    assert svc.exact_search_max_points() == 100_000
    svc._cfg.search = dataclasses.replace(Tuning(), n_e0=5_000)
    assert svc.exact_search_max_points() == 20_000


class _Db:
    """A database whose sizing count or statement fails as asked."""

    def __init__(self, fail: BaseException) -> None:
        self.fail = fail
        self.ran = 0

    async def run(self, fn: Any, **_kw: Any) -> Any:  # noqa: ANN401
        self.ran += 1
        raise self.fail


class _Sizer:
    def __init__(self, sizing: Any = None, fail: BaseException | None = None) -> None:  # noqa: ANN401
        self.sizing, self.fail = sizing, fail

    async def of(self, _q: Any, **_kw: Any) -> Any:  # noqa: ANN401
        if self.fail is not None:
            raise self.fail
        return self.sizing


def _query() -> Any:  # noqa: ANN401
    from app.services.vector_db.pgvector import dense

    return dense.Query("o", 1, 1, 4, "cosine", "[1,0,0,0]", scope=None, leg=10)  # type: ignore[arg-type]


async def test_pgvector_refuses_instead_of_the_bounded_path_when_the_count_fails() -> None:
    from app.core.db import DbTimeout
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    db = _Db(DbTimeout("slow"))
    with pytest.raises(ExactSearchRefused):
        await dense.search(db, _Sizer(fail=DbTimeout("slow")), _query(), Tuning(), exact=True)  # type: ignore[arg-type]
    assert db.ran == 0, "no bounded read is issued in its place"


@pytest.mark.parametrize("fail", ["timeout", "admission"])
async def test_pgvector_refuses_instead_of_the_bounded_path_when_the_exact_tier_cannot_run(fail: str) -> None:
    from app.core.db import DbTimeout
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    db = _Db(DbTimeout("slow") if fail == "timeout" else dense.Rejected("no slot"))
    with pytest.raises(ExactSearchRefused):
        await dense.search(db, _Sizer(_sizing(100)), _query(), Tuning(), exact=True)  # type: ignore[arg-type]
    assert db.ran == 1, "the exact statement ran once and nothing replaced it"


# ---- pgvector: a busy store is not "too many" ----

def test_pgvector_tells_a_count_that_ran_out_of_time_from_too_many_candidates() -> None:
    """A count that ran out of its budget says nothing about the size: refusing it as "too many" sent a two-record filter to the
    top-passages ranking and, with no hit among them, told the model to narrow a filter that was already small."""
    from app.services.vector_db.errors import EXACT_BUSY, EXACT_TOO_MANY
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    timed_out = dense.Sizing(n_hat=160_001, capped=True, own_leaf=False, leaf_rows=0, assumed=True)
    with pytest.raises(ExactSearchRefused) as busy:
        dense.choose(timed_out, 50, Tuning(), exact=True)
    with pytest.raises(ExactSearchRefused) as many:
        dense.choose(_sizing(160_001), 50, Tuning(), exact=True)
    assert (busy.value.reason, many.value.reason) == (EXACT_BUSY, EXACT_TOO_MANY)


@pytest.mark.parametrize("fail", ["count", "timeout", "admission"])
async def test_pgvector_refuses_as_busy_when_it_cannot_count_or_scan_in_time(fail: str) -> None:
    from app.core.db import DbTimeout
    from app.services.vector_db.errors import EXACT_BUSY
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    db = _Db(DbTimeout("slow") if fail != "admission" else dense.Rejected("no slot"))
    sizer = _Sizer(fail=DbTimeout("slow")) if fail == "count" else _Sizer(_sizing(100))
    with pytest.raises(ExactSearchRefused) as refused:
        await dense.search(db, sizer, _query(), Tuning(), exact=True)  # type: ignore[arg-type]
    assert refused.value.reason == EXACT_BUSY


async def test_pgvector_recounts_for_an_exact_search_once_a_timed_out_count_is_a_few_seconds_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out count is remembered as "too many to count" for a minute, which is right for the index tiers (they serve it) but
    refused every exact search on that filter for the minute, after the load had gone. An exact search reuses it only briefly."""
    from app.core.db import DbTimeout
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning
    from app.services.vector_db.pgvector.visibility import Scope

    class Db:
        runs, slow = 0, True

        async def run(self, fn: Any, **_: Any) -> Any:  # noqa: ANN401
            Db.runs += 1
            if Db.slow:
                raise DbTimeout("busy")
            return ("points_s_x", 1_000_000), 12, False, 0

    clock = [1_000.0]
    monkeypatch.setattr(dense.time, "monotonic", lambda: clock[0])
    q = dense.Query("o" * 24, 1, 1, 4, "cosine", "[0,0,0,0]", Scope(must_vrids=["v1", "v2"]), 10)
    sizer = dense.Sizer(Db(), Tuning())
    assert (await sizer.of(q, exact=True)).assumed
    Db.slow = False
    assert (await sizer.of(q, exact=True)).assumed and Db.runs == 1          # within the brief reuse: not counted again
    assert (await sizer.of(q)).assumed and Db.runs == 1                      # the index tiers keep it for the minute
    clock[0] += dense.EXACT_ASSUMED_REUSE_S + 0.1
    assert (await sizer.of(q)).assumed and Db.runs == 1
    again = await sizer.of(q, exact=True)
    assert (again.n_hat, again.assumed, Db.runs) == (12, False, 2)


async def test_pgvector_asks_the_sizer_for_an_exact_count_only_for_an_exact_search() -> None:
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning

    asked: list[bool] = []

    class Sizer:
        async def of(self, _q: Any, *, exact: bool = False) -> Any:  # noqa: ANN401
            asked.append(exact)
            return _sizing(100_000_000, capped=True)

    with pytest.raises(ExactSearchRefused):
        await dense.search(_Db(RuntimeError("unused")), Sizer(), _query(), Tuning(), exact=True)  # type: ignore[arg-type]
    assert asked == [True]


async def test_pgvector_counts_an_exact_search_up_to_its_own_ceiling_when_the_index_cap_stopped_the_count() -> None:
    """An owned leaf's count stops at the point where the index is the better answer (about 10,000 of a 50,000-row leaf), far
    below what an exact scan reads: a filter of 12,000 was refused as too many and ranked from the top passages instead."""
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning
    from app.services.vector_db.pgvector.visibility import Scope

    t = Tuning()
    caps: list[int] = []

    class Db:
        async def run(self, fn: Any, **_: Any) -> Any:  # noqa: ANN401
            class Tx:
                async def fetchrow(self, *_a: Any) -> Any:  # noqa: ANN401
                    return {"relname": "points_o_x", "reltuples": 50_000}

                async def fetchval(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
                    if sql == dense._TOMBSTONES:
                        return 0
                    cap = args[4 + len(q.scope.args())]
                    caps.append(cap)
                    return min(12_000, cap)

            return await fn(Tx())

    q = dense.Query("o" * 24, 1, 1, 4, "cosine", "[0,0,0,0]", Scope(must_vrids=["v1", "v2"]), 10)
    sizer = dense.Sizer(Db(), t)
    index = await sizer.of(q)
    assert index.capped and index.n_hat < 12_000, "the index tiers keep their capped count"
    exact = await sizer.of(q, exact=True)
    assert (exact.n_hat, exact.capped) == (12_000, False)
    assert dense.choose(exact, 50, t, exact=True).tier in (dense.Tier.E0, dense.Tier.E0X)
    assert caps[-1] == dense.exact_count_cap(t)
    assert (await sizer.of(q)).n_hat == index.n_hat


async def test_pgvector_counts_an_exact_search_whose_leaf_estimate_alone_is_past_its_ceiling() -> None:
    """A leaf at most ``n_own`` rows is not counted: its size stands for the filter's candidates. With an exact ceiling
    below ``n_own`` (both are settings), a 5,000-row leaf refused an exact search whose filter admits 100."""
    from app.services.vector_db.pgvector import dense
    from app.services.vector_db.pgvector.tuning import Tuning
    from app.services.vector_db.pgvector.visibility import Scope

    t = dataclasses.replace(Tuning(), n_e0=1_000, n_own=10_000)
    counted: list[int] = []

    class Db:
        async def run(self, fn: Any, **_: Any) -> Any:  # noqa: ANN401
            class Tx:
                async def fetchrow(self, *_a: Any) -> Any:  # noqa: ANN401
                    return {"relname": "points_s_x", "reltuples": 5_000}

                async def fetchval(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
                    if sql == dense._TOMBSTONES:
                        return 0
                    counted.append(args[4 + len(q.scope.args())])
                    return 100

            return await fn(Tx())

    q = dense.Query("o" * 24, 1, 1, 4, "cosine", "[0,0,0,0]", Scope(must_vrids=["v1", "v2"]), 10)
    sizer = dense.Sizer(Db(), t)
    assert (await sizer.of(q)).n_hat == 5_000 and not counted, "the index tiers keep the leaf's figure"
    exact = await sizer.of(q, exact=True)
    assert (exact.n_hat, exact.capped, counted) == (100, False, [dense.exact_count_cap(t)])
    assert dense.choose(exact, 50, t, exact=True).tier is dense.Tier.E0
