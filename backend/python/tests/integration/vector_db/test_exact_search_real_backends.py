"""``HybridSearchRequest.exact`` on each real store: inside a virtual-record filter the dense leg returns exactly the brute-force
top points (recall 1.000, ties at the store's score precision aside), and each call is shown to have taken the store's exact
path (Qdrant ``SearchParams.exact``, OpenSearch ``knn_score`` over the filter, Redis ``HYBRID_POLICY ADHOC_BF``, pgvector tier
``e0``/``e0x``), not an approximate walk that happened to agree.

The corpus is clustered and heavy-tailed in chunks per record (most records one or two chunks, a few hundreds). Two gates:

* every run of the store jobs: a corpus of about 11,400 points, admitted sets of about 5,700 points (any records, and medium or
  heavy ones only), 25 queries each;
* at each store's cap (marked ``slow`` and ``exact_at_cap``; deselected unless ``EXACT_AT_CAP_GATE=1``, which is what keeps
  it out of the store jobs, as their lanes do not filter ``slow`` and fail on a skip): a corpus of at least 1.3 x the cap and one admitted set
  filled to the cap (Qdrant 100,000 points, OpenSearch 40,000, Redis 20,000, pgvector 100,000 on its ``e0x`` tier), 10 queries.

Run, one store at a time (add ``EXACT_AT_CAP_GATE=1`` for the at-cap rows):
  QDRANT_HOST=localhost pytest tests/integration/vector_db/test_exact_search_real_backends.py -m integration -k Qdrant
  REDIS_VECTOR_HOST=localhost ... -k Redis;  OPENSEARCH_HOST=localhost ... -k OpenSearch
  KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> KERNEL_TEST_MIGRATE_PYTHON=<venv> ... -k PgVector --basetemp=<short>
"""

from __future__ import annotations

import dataclasses
import random
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
import pytest_asyncio

from app.services.vector_db.models import (
    CollectionConfig,
    HybridSearchRequest,
    VectorPoint,
)
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)
from tests.integration.vector_db.conftest import make_collection
from tests.integration.vector_db.helpers import point_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(1800)]

ORG = "e" * 24
DIM = 48
TOPICS = 24
K = 20
QUERIES = 25
# How far apart two scores must be for each store to tell them apart: it keeps float16 vectors (Qdrant, Redis, pgvector's halfvec) or float32
# (OpenSearch). Redis also adds the products up in float16 on a CPU that can (AVX512-FP16), which puts a score up to 9e-4 off and two of them
# twice that (``half_precision_scores``): on such a CI runner it orders points differently from any other.
TIE = {"qdrant": 3e-4, "redis": 1.8e-3, "pgvector": 3e-4, "opensearch": 1e-5}
HALF = {"qdrant", "redis", "pgvector"}


@dataclasses.dataclass
class Corpus:
    points: list[VectorPoint]
    vectors: dict[str, np.ndarray]           # point id -> vector as sent
    vrid_of: dict[str, str]                   # point id -> virtual record
    chunks: dict[str, list[str]]              # virtual record -> point ids
    centers: np.ndarray


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v)


def corpus(seed: int = 7, *, embedding_model: str | None = None, scale: int = 1) -> Corpus:
    """Light records (1-2 chunks), medium (5-30) and heavy (150-300); each chunk near its record's topic. ``scale`` multiplies the
    records of each kind (about 11,400 points at 1)."""
    rng = np.random.default_rng(seed)
    pick = random.Random(seed)
    centers = np.stack([_unit(rng.normal(size=DIM)) for _ in range(TOPICS)])
    sizes = [pick.randint(1, 2) for _ in range(2_400 * scale)] + [pick.randint(5, 30) for _ in range(300 * scale)] + \
            [pick.randint(150, 300) for _ in range(12 * scale)]
    points, vectors, vrid_of, chunks = [], {}, {}, {}
    for r, size in enumerate(sizes):
        vrid, topic = f"vr-{r}", pick.randrange(TOPICS)
        for c in range(size):
            pid = point_id(f"exact/{r}/{c}")
            vec = _unit(0.55 * centers[topic] + rng.normal(scale=0.35, size=DIM) / np.sqrt(DIM) * 4)
            meta = {"orgId": ORG, "virtualRecordId": vrid, "blockIndex": c}
            if embedding_model:
                meta["embeddingModel"] = embedding_model
            points.append(VectorPoint(id=pid, dense_vector=vec.tolist(),
                                      payload={"page_content": f"chunk {c} of {vrid}", "metadata": meta,
                                               "connectorIds": ["c1"], "recordGroupIds": []}))
            vectors[pid], vrid_of[pid] = vec, vrid
            chunks.setdefault(vrid, []).append(pid)
    return Corpus(points, vectors, vrid_of, chunks, centers)


def admitted_sets(c: Corpus, cap: int) -> dict[str, list[str]]:
    """Virtual records drawn in a seeded order until their points reach the cap: any record, and medium or heavy ones only."""
    out: dict[str, list[str]] = {}
    limit = min(cap, len(c.points) // 2)
    for name, keep in (("mixed", lambda n: True), ("heavy", lambda n: n >= 5)):
        order = [v for v in c.chunks if keep(len(c.chunks[v]))]
        random.Random(name).shuffle(order)
        chosen, points = [], 0
        for vrid in order:
            if points + len(c.chunks[vrid]) > limit:
                continue
            chosen.append(vrid)
            points += len(c.chunks[vrid])
        out[name] = chosen
    return out


def queries(c: Corpus, n: int = QUERIES) -> list[np.ndarray]:
    rng = np.random.default_rng(99)
    return [_unit(c.centers[i % TOPICS] + rng.normal(scale=0.6, size=DIM) / np.sqrt(DIM) * 4) for i in range(n)]


def missed(store: str, c: Corpus, vrids: list[str], query: np.ndarray, got: list[str]) -> list[str]:
    """Brute-force top-K points of the admitted set that the store did not return, ties at its precision aside."""
    ids = [pid for v in vrids for pid in c.chunks[v]]
    mat = np.stack([c.vectors[pid] for pid in ids])
    q = query
    if store in HALF:
        mat, q = mat.astype(np.float16).astype(np.float64), query.astype(np.float16).astype(np.float64)
    scores = (mat @ q) / (np.linalg.norm(mat, axis=1) * np.linalg.norm(q))
    order = np.argsort(-scores)
    kth = scores[order[K - 1]]
    truth = {ids[i] for i in order[:K]}
    score_of = dict(zip(ids, scores, strict=True))
    lost = truth - set(got)
    # A missing point is a tie only when what was returned in its place scores at the boundary too: the kth point is
    # always within the tolerance of itself, so its absence alone proves nothing.
    if any(score_of.get(pid, -np.inf) < kth - TIE[store] for pid in got if pid not in truth):
        return sorted(lost)
    return [pid for pid in lost if abs(score_of[pid] - kth) > TIE[store]]


@pytest.mark.parametrize("store", sorted(TIE))
async def test_the_oracle_never_takes_a_low_replacement_of_the_kth_point_for_a_tie(store: str) -> None:
    ids = [f"p{i}" for i in range(K + 2)]
    angles = [0.05 * i for i in range(K + 1)] + [1.5]
    c = Corpus(points=[], vectors={pid: np.array([np.cos(a), np.sin(a)]) for pid, a in zip(ids, angles, strict=True)},
               vrid_of=dict.fromkeys(ids, "v"), chunks={"v": ids}, centers=np.zeros((1, 2)))
    query = np.array([1.0, 0.0])
    assert missed(store, c, ["v"], query, ids[:K]) == []
    assert missed(store, c, ["v"], query, [*ids[:K - 1], ids[-1]]) == [ids[K - 1]]


def half_precision_scores(vectors: np.ndarray, query: np.ndarray) -> np.ndarray:
    """The scores Redis 8.4 gives float16 vectors on a CPU with AVX512-FP16, on any CPU (VectorSimilarity, ``IP_AVX512FP16_VL_FP16.h``): 32 sums of
    products side by side, the remainder of the dimensions first, then the halves of the 32 added up, and 1 minus that, each step rounded to float16."""
    def stored(v: np.ndarray) -> np.ndarray:
        v = v.astype(np.float16).astype(np.float32)
        return (v / np.linalg.norm(v, axis=-1, keepdims=True)).astype(np.float16)

    v, q = stored(vectors).astype(np.float64), stored(query).astype(np.float64)
    first = v.shape[1] % 32
    sums = np.zeros((len(v), 32), np.float16)
    sums[:, :first] = v[:, :first] * q[:first]
    for i in range(first, v.shape[1], 32):
        sums = (sums + v[:, i:i + 32] * q[i:i + 32]).astype(np.float16)
    while sums.shape[1] > 1:
        half = sums.shape[1] // 2
        sums = sums[:, :half] + sums[:, half:]
    return 1.0 - (np.float16(1) - sums[:, 0]).astype(np.float64)


async def test_the_oracle_takes_an_order_that_only_half_precision_gives_for_a_tie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever CPU runs this: an exact scan by such scores passes, whichever of two equal scores comes first, and did not at the allowance for
    vectors that are only kept in float16."""
    c = corpus()
    asked: list[tuple[list[str], np.ndarray, list[str]]] = []
    for vrids in admitted_sets(c, len(c.points)).values():
        ids = [pid for v in vrids for pid in c.chunks[v]]
        mat = np.stack([c.vectors[pid] for pid in ids])
        for query in queries(c):
            scores = half_precision_scores(mat, query)
            orders = (np.argsort(-scores, kind="stable"), len(ids) - 1 - np.argsort(-scores[::-1], kind="stable"))
            asked.extend((vrids, query, [ids[i] for i in order[:K]]) for order in orders)
    assert not [lost for vrids, query, got in asked if (lost := missed("redis", c, vrids, query, got))]
    monkeypatch.setitem(TIE, "redis", TIE["qdrant"])
    assert [lost for vrids, query, got in asked if (lost := missed("redis", c, vrids, query, got))]


async def upsert(svc: IVectorDBService, collection: str, c: Corpus) -> None:
    for start in range(0, len(c.points), 1_000):
        await svc.upsert_points(collection, c.points[start:start + 1_000])
    if svc.get_service_name() == "opensearch":
        await svc.get_service_client().indices.refresh(index=collection)


def at_cap(c: Corpus, cap: int) -> list[str]:
    """Virtual records drawn in a seeded order until their points reach ``cap``: the largest set the caller scans exactly."""
    order = list(c.chunks)
    random.Random("at-cap").shuffle(order)
    chosen, points = [], 0
    for vrid in order:
        if points + len(c.chunks[vrid]) <= cap:
            chosen.append(vrid)
            points += len(c.chunks[vrid])
    return chosen


async def check(
    store: str, svc: IVectorDBService, collection: str, c: Corpus, taken: list[bool], *,
    sets: dict[str, list[str]] | None = None, n_queries: int = QUERIES,
) -> None:
    """Every query of every admitted set: recall 1.000 against brute force, and the exact path taken on each call."""
    cap = svc.exact_search_max_points()
    for name, vrids in (sets or admitted_sets(c, cap)).items():
        points = sum(len(c.chunks[v]) for v in vrids)
        flt = await svc.filter_collection(must={"orgId": ORG, "virtualRecordId": vrids})
        assert await svc.count_points(collection, flt) == points
        for query in queries(c, n_queries):
            taken.clear()
            [hits] = await svc.query_nearest_points(collection, [HybridSearchRequest(
                dense_query=query.tolist(), filter=flt, limit=K, exact=True, with_payload=False)])
            assert taken and all(taken), f"{store}/{name}: the exact path was not taken"
            assert len(hits) == K and not any(h.degraded for h in hits)
            assert not missed(store, c, vrids, query, [h.id for h in hits]), f"{store}/{name} ({points} points): recall < 1"


# ---- per store: the exact-path spy, and one fill ----

def spy_qdrant(monkeypatch: pytest.MonkeyPatch, taken: list[bool]) -> None:
    from app.services.vector_db.qdrant.utils import QdrantUtils

    original = QdrantUtils.search_request_to_qdrant

    def spy(req: HybridSearchRequest, quantization: Any = None, *, acorn: bool = False,  # noqa: ANN401
            scoped_idf: bool = False) -> Any:  # noqa: ANN401
        legs = original(req, quantization, acorn=acorn, scoped_idf=scoped_idf)
        taken.extend(bool(leg.params and leg.params.exact and leg.params.quantization.ignore)
                     for leg in legs if leg.using == "dense")
        return legs

    monkeypatch.setattr(QdrantUtils, "search_request_to_qdrant", staticmethod(spy))


def test_the_qdrant_spy_takes_every_argument_the_converter_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from app.services.vector_db.qdrant.utils import QdrantUtils

    # The service passes ``acorn`` by keyword; a spy narrower than the converter fails before any assertion.
    wanted = inspect.signature(QdrantUtils.search_request_to_qdrant).parameters.keys()
    spy_qdrant(monkeypatch, [])
    assert inspect.signature(QdrantUtils.search_request_to_qdrant).parameters.keys() == wanted


def spy_opensearch(svc: IVectorDBService, monkeypatch: pytest.MonkeyPatch, taken: list[bool]) -> None:
    client = svc.get_service_client()
    original = client.search

    async def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        query = (kwargs.get("body") or {}).get("query") or {}
        taken.append("script_score" in query and query["script_score"]["script"]["source"] == "knn_score"
                     and "knn" not in query)
        return await original(*args, **kwargs)

    monkeypatch.setattr(client, "search", spy)


def spy_redis(svc: IVectorDBService, monkeypatch: pytest.MonkeyPatch, taken: list[bool]) -> list[str]:
    # A search leg runs through ``_bounded_search`` on a held pool connection, not the client's ``execute_command``.
    original = svc._bounded_search
    profiled: list[str] = []

    async def spy(*args: Any) -> Any:  # noqa: ANN401
        if args and args[0] == "FT.SEARCH" and "KNN" in str(args[2]):
            taken.append("HYBRID_POLICY ADHOC_BF" in args[2])
            if not profiled:
                profile = await svc.search_client.execute_command("FT.PROFILE", args[1], "SEARCH", "QUERY", *args[2:])
                profiled.append(repr(profile))
        return await original(*args)

    monkeypatch.setattr(svc, "_bounded_search", spy)
    return profiled


def spy_pgvector(monkeypatch: pytest.MonkeyPatch, taken: list[bool], tiers: list[str]) -> None:
    from app.services.vector_db.pgvector import dense

    original, choose = dense.search, dense.choose
    sized: list[tuple] = []

    def seen(sz: Any, leg: int, t: Any, **kw: Any) -> Any:  # noqa: ANN401
        sized.append((sz.n_hat, sz.capped, sz.assumed, kw.get("exact")))
        return choose(sz, leg, t, **kw)

    async def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        leg, sizing = await original(*args, **kwargs)
        tiers.append(leg.plan.tier.value)
        taken.append(leg.plan.tier in (dense.Tier.E0, dense.Tier.E0X) and leg.degraded is None)
        assert sized and sized[-1][-1] is True and not sized[-1][1], sized[-1:]
        return leg, sizing

    monkeypatch.setattr(dense, "choose", seen)
    monkeypatch.setattr(dense, "search", spy)


async def filled_collection(svc: IVectorDBService, prefix: str, c: Corpus) -> str:
    col = make_collection(prefix)
    await svc.create_collection(col, CollectionConfig(embedding_size=DIM, enable_sparse=False))
    await upsert(svc, col, c)
    return col


@pytest_asyncio.fixture(loop_scope="module")
async def pg_store(env: Any) -> AsyncIterator[Any]:  # noqa: ANN401, F811
    from app.services.vector_db.pgvector.config import PgVectorConfig
    from app.services.vector_db.pgvector.pgvector import PgVectorService
    from app.services.vector_db.pgvector.tuning import Tuning

    port = env.start_bouncer()
    # A slow shared test machine must not turn the candidate count into a timeout: a count that runs out of time is a refusal
    # as busy (tested in the unit suite), and this test is about the scan that follows a count.
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port),
                                                      pool_max=4, placement="none", search=Tuning(e0_timeout_ms=10_000)))
    yield svc
    await svc.disconnect()


async def no_vector_point_is_not_ranked(svc: IVectorDBService, prefix: str) -> None:
    """A point written with no dense vector, inside the admitted set: a dense-only exact search does not rank it, and does
    not fail over it."""
    col = make_collection(prefix)
    await svc.create_collection(col, CollectionConfig(embedding_size=DIM, enable_sparse=False))
    try:
        rng = np.random.default_rng(3)

        def point(name: str, vector: list[float] | None) -> VectorPoint:
            meta = {"orgId": ORG, "virtualRecordId": "nv-1", "blockIndex": len(name)}
            return VectorPoint(id=point_id(f"novec/{name}"), dense_vector=vector,
                               payload={"page_content": name, "metadata": meta, "connectorIds": ["c1"],
                                        "recordGroupIds": []})

        held = [point(f"v{i}", _unit(rng.normal(size=DIM)).tolist()) for i in range(3)]
        await svc.upsert_points(col, [*held, point("none", None)])
        if svc.get_service_name() == "opensearch":
            await svc.get_service_client().indices.refresh(index=col)
        flt = await svc.filter_collection(must={"orgId": ORG, "virtualRecordId": ["nv-1"]})
        assert await svc.count_points(col, flt) == 4
        [hits] = await svc.query_nearest_points(col, [HybridSearchRequest(
            dense_query=_unit(rng.normal(size=DIM)).tolist(), filter=flt, limit=10, exact=True, with_payload=False)])
        assert sorted(h.id for h in hits) == sorted(p.id for p in held)
        assert not any(h.degraded for h in hits)
    finally:
        await svc.delete_collection(col)


# ---- the gate on a small corpus: every store, every run of the store jobs ----

class TestQdrant:
    @pytest_asyncio.fixture(scope="class", loop_scope="module")
    async def filled(self, qdrant_service: IVectorDBService) -> AsyncIterator[tuple[str, Corpus]]:
        c = corpus()
        col = await filled_collection(qdrant_service, "exact_q", c)
        yield col, c
        await qdrant_service.delete_collection(col)

    async def test_exact_search_equals_brute_force_and_takes_the_exact_path(
        self, qdrant_service: IVectorDBService, filled: tuple[str, Corpus], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        taken: list[bool] = []
        spy_qdrant(monkeypatch, taken)
        await check("qdrant", qdrant_service, *filled, taken)


    async def test_a_point_with_no_vector_is_not_ranked_by_the_exact_dense_leg(
        self, qdrant_service: IVectorDBService,
    ) -> None:
        await no_vector_point_is_not_ranked(qdrant_service, "novec_q")


class TestOpenSearch:
    @pytest_asyncio.fixture(scope="class", loop_scope="module")
    async def filled(self, opensearch_service: IVectorDBService) -> AsyncIterator[tuple[str, Corpus]]:
        c = corpus()
        col = await filled_collection(opensearch_service, "exact_os", c)
        yield col, c
        await opensearch_service.delete_collection(col)

    async def test_exact_search_equals_brute_force_and_takes_the_exact_path(
        self, opensearch_service: IVectorDBService, filled: tuple[str, Corpus], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        taken: list[bool] = []
        spy_opensearch(opensearch_service, monkeypatch, taken)
        await check("opensearch", opensearch_service, *filled, taken)


    async def test_a_point_with_no_vector_is_not_ranked_by_the_exact_dense_leg(
        self, opensearch_service: IVectorDBService,
    ) -> None:
        await no_vector_point_is_not_ranked(opensearch_service, "novec_os")


class TestRedis:
    @pytest_asyncio.fixture(scope="class", loop_scope="module")
    async def filled(self, redis_service: IVectorDBService) -> AsyncIterator[tuple[str, Corpus]]:
        c = corpus()
        col = await filled_collection(redis_service, "exact_r", c)
        yield col, c
        await redis_service.delete_collection(col)

    async def test_exact_search_equals_brute_force_and_takes_the_exact_path(
        self, redis_service: IVectorDBService, filled: tuple[str, Corpus], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        taken: list[bool] = []
        profiled = spy_redis(redis_service, monkeypatch, taken)
        await check("redis", redis_service, *filled, taken)
        assert profiled and "ADHOC_BF" in profiled[0], "the engine ran the KNN leg as brute force"


    async def test_a_point_with_no_vector_is_not_ranked_by_the_exact_dense_leg(
        self, redis_service: IVectorDBService,
    ) -> None:
        await no_vector_point_is_not_ranked(redis_service, "novec_r")


class TestPgVector:
    async def test_exact_search_equals_brute_force_and_takes_the_exact_path(
        self, pg_store: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        c = corpus(embedding_model=f"p:m:{DIM}")
        await upsert(pg_store, "records", c)
        taken: list[bool] = []
        spy_pgvector(monkeypatch, taken, [])
        await check("pgvector", pg_store, "records", c, taken)

    async def test_a_point_with_no_vector_is_not_ranked_by_the_exact_dense_leg(self, pg_store: Any) -> None:  # noqa: ANN401
        from app.services.vector_db.pgvector.errors import PgVectorError

        # The store keeps no point without a vector (``retrieval.points.embedding`` is NOT NULL): the write is refused.
        meta = {"orgId": ORG, "virtualRecordId": "nv-1", "blockIndex": 0, "embeddingModel": f"p:m:{DIM}"}
        with pytest.raises(PgVectorError, match="no dense vector"):
            await pg_store.upsert_points("records", [VectorPoint(id=point_id("novec/pg"), dense_vector=None,
                                                                 payload={"page_content": "x", "metadata": meta})])


# ---- the gate at each store's cap: a corpus of 1.3 x the cap, the admitted set filled to the cap ----

AT_CAP_QUERIES = 10
# Records of each kind per unit of ``corpus(scale=)``: about 11,400 points, so the scale that holds 1.3 x a cap.
_POINTS_PER_SCALE = 11_400

# Deselected, not skipped, without EXACT_AT_CAP_GATE=1 (tests/support/exact_at_cap.py): a skip fails the store jobs.
at_cap_gate = [pytest.mark.slow, pytest.mark.exact_at_cap]


def _at_cap_corpus(cap: int, **kw: Any) -> Corpus:  # noqa: ANN401
    return corpus(scale=-(-int(1.3 * cap) // _POINTS_PER_SCALE), **kw)


async def _check_at_cap(store: str, svc: IVectorDBService, collection: str, c: Corpus, taken: list[bool]) -> int:
    cap = svc.exact_search_max_points()
    vrids = at_cap(c, cap)
    points = sum(len(c.chunks[v]) for v in vrids)
    assert len(c.points) >= 1.3 * cap and points >= cap - 300, (len(c.points), points, cap)
    await check(store, svc, collection, c, taken, sets={"at_cap": vrids}, n_queries=AT_CAP_QUERIES)
    return points


@pytest.mark.parametrize("cap", [100_000], ids=["qdrant_100k"])
class TestQdrantAtCap:
    pytestmark = at_cap_gate

    async def test_exact_search_at_the_cap(self, qdrant_service: IVectorDBService, cap: int, monkeypatch: pytest.MonkeyPatch) -> None:
        assert qdrant_service.exact_search_max_points() == cap
        c = _at_cap_corpus(cap)
        col = await filled_collection(qdrant_service, "exact_q_cap", c)
        try:
            taken: list[bool] = []
            spy_qdrant(monkeypatch, taken)
            await _check_at_cap("qdrant", qdrant_service, col, c, taken)
        finally:
            await qdrant_service.delete_collection(col)


@pytest.mark.parametrize("cap", [40_000], ids=["opensearch_40k"])
class TestOpenSearchAtCap:
    pytestmark = at_cap_gate

    async def test_exact_search_at_the_cap(
        self, opensearch_service: IVectorDBService, cap: int, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert opensearch_service.exact_search_max_points() == cap
        c = _at_cap_corpus(cap)
        col = await filled_collection(opensearch_service, "exact_os_cap", c)
        try:
            taken: list[bool] = []
            spy_opensearch(opensearch_service, monkeypatch, taken)
            await _check_at_cap("opensearch", opensearch_service, col, c, taken)
        finally:
            await opensearch_service.delete_collection(col)


@pytest.mark.parametrize("cap", [20_000], ids=["redis_20k"])
class TestRedisAtCap:
    pytestmark = at_cap_gate

    async def test_exact_search_at_the_cap(self, redis_service: IVectorDBService, cap: int, monkeypatch: pytest.MonkeyPatch) -> None:
        assert redis_service.exact_search_max_points() == cap
        c = _at_cap_corpus(cap)
        col = await filled_collection(redis_service, "exact_r_cap", c)
        try:
            taken: list[bool] = []
            profiled = spy_redis(redis_service, monkeypatch, taken)
            await _check_at_cap("redis", redis_service, col, c, taken)
            assert profiled and "ADHOC_BF" in profiled[0]
        finally:
            await redis_service.delete_collection(col)


class TestPgVectorAtCap:
    pytestmark = at_cap_gate

    async def test_exact_search_at_the_cap_runs_the_e0x_tier(self, pg_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        cap = pg_store.exact_search_max_points()
        assert cap == 100_000
        c = _at_cap_corpus(cap, embedding_model=f"p:m:{DIM}")
        await upsert(pg_store, "records", c)
        taken: list[bool] = []
        tiers: list[str] = []
        spy_pgvector(monkeypatch, taken, tiers)
        await _check_at_cap("pgvector", pg_store, "records", c, taken)
        assert tiers and set(tiers) == {"e0x"}, "past n_e0 the exact scan is the e0x tier"
