"""Store adapters take a float32 row as well as a provider's list (prepared Qdrant gRPC points, array-aware adapters)."""

from __future__ import annotations

import asyncio
import random
import secrets
import struct
import threading
import time
import warnings
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import numpy as np
import pytest
from grpc import aio as grpc_aio
from qdrant_client import grpc
from qdrant_client.conversions.conversion import RestToGrpc
from qdrant_client.grpc import points_service_pb2_grpc
from qdrant_client.http import models as rest

from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)
from app.services.vector_db import traffic
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import SparseVector, VectorPoint
from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.pgvector import writes as pg_writes
from app.services.vector_db.pgvector.errors import PgVectorError
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis import utils as redis_utils
from app.services.vector_db.traffic import (
    VectorLane,
    govern_vector_traffic,
    reset_vector_traffic,
)
from app.services.vector_db.wire_executor import vector_wire_executor
from tests.support.qdrant_writes import update_result

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "6fa9a3b0c1d24e5f8a7b9c0d"


def _points(rng: random.Random, n: int, dims: int, *, sparse: bool = True) -> tuple[list[VectorPoint], list[VectorPoint]]:
    """The same points twice: a provider's float64 list, and the float32 row the writer holds."""
    lists, rows = [], []
    for i in range(n):
        values = [rng.uniform(-1.5, 1.5) for _ in range(dims)]
        pid = f"{rng.getrandbits(128):032x}"
        pid = f"{pid[:8]}-{pid[8:12]}-{pid[12:16]}-{pid[16:20]}-{pid[20:]}"
        sp = SparseVector(indices=sorted(rng.sample(range(1, 50_000), 7)), values=[rng.random() for _ in range(7)]) if sparse else None
        payload = {"page_content": f"point {i} é 日本", "metadata": {"orgId": ORG, "virtualRecordId": f"v{i % 3}", "blockIndex": i}}
        lists.append(VectorPoint(id=pid, dense_vector=values, sparse_vector=sp, payload=payload))
        rows.append(VectorPoint(id=pid, dense_vector=np.asarray(values, dtype=np.float32), sparse_vector=sp, payload=payload))
    return lists, rows


def _seed() -> random.Random:
    seed = secrets.randbits(32)
    print(f"seed {seed}")
    return random.Random(seed)


def _float16_ulps(a: float, b: float) -> float:
    x, y = np.float16(a), np.float16(b)
    spacing = float(np.spacing(max(abs(x), abs(y), np.float16(6e-5))))
    return abs(float(x) - float(y)) / spacing


def test_row_and_list_write_the_same() -> None:
    lists, rows = _points(_seed(), 40, 96)
    # what today's list path sends is built from the float32 values the proto stores
    same = [VectorPoint(id=p.id, dense_vector=p.dense_vector.tolist(), sparse_vector=p.sparse_vector, payload=p.payload) for p in rows]

    # Qdrant gRPC: byte-equal to what the client builds from today's REST point, and no deprecated `Vector.data`
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        built = QdrantUtils.vector_points_to_grpc(rows)
    assert len(built) == len(rows)
    for p, wire in zip(same, built, strict=True):
        oracle = RestToGrpc.convert_point_struct(
            rest.PointStruct(
                id=p.id,
                vector={"dense": p.dense_vector, "sparse": rest.SparseVector(indices=p.sparse_vector.indices, values=p.sparse_vector.values)},
                payload=p.payload,
            )
        )
        assert wire.SerializeToString() == oracle.SerializeToString()
        named = wire.vectors.vectors.vectors
        assert named["dense"].WhichOneof("vector") == "dense" and named["sparse"].WhichOneof("vector") == "sparse"
    # float64 provider lists reach the same proto, so the stored value is the float32 either way
    assert [w.SerializeToString() for w in QdrantUtils.vector_points_to_grpc(lists)] == [w.SerializeToString() for w in built]

    # Qdrant REST: the Batch of a row is the Batch of its values
    assert [b.model_dump() for b in QdrantUtils.vector_points_to_batches(rows)] == [b.model_dump() for b in QdrantUtils.vector_points_to_batches(same)]

    # OpenSearch: the document
    assert [OpenSearchUtils.vector_point_to_document(p) for p in rows] == [OpenSearchUtils.vector_point_to_document(p) for p in same]

    # Redis FLOAT32: exact; FLOAT16: within one float16 ULP of the provider list (the list path rounds a float64 once, the row twice)
    for p_row, p_list in zip(rows, lists, strict=True):
        assert redis_utils.vector_to_bytes(p_row.dense_vector, "FLOAT32") == redis_utils.vector_to_bytes(p_list.dense_vector, "FLOAT32")
        a = np.frombuffer(redis_utils.vector_to_bytes(p_row.dense_vector, "FLOAT16"), dtype="<f2")
        b = np.frombuffer(redis_utils.vector_to_bytes(p_list.dense_vector, "FLOAT16"), dtype="<f2")
        assert all(_float16_ulps(float(x), float(y)) <= 1.0 for x, y in zip(a, b, strict=True))
        # a row packs to the same bytes as struct.pack of its own values, and a hash carries the same fields
        assert redis_utils.vector_to_bytes(p_row.dense_vector, "FLOAT16") == struct.pack(f"<{len(p_row.dense_vector)}e", *p_row.dense_vector.tolist())
    assert redis_utils.vector_point_to_hash_fields(rows[0], "FLOAT32") == redis_utils.vector_point_to_hash_fields(same[0], "FLOAT32")

    # pgvector halfvec text: within one float16 ULP of the list's
    for p_row, p_list in zip(rows, lists, strict=True):
        a = [float(x) for x in pg_writes.halfvec_text(p_row.dense_vector).strip("[]").split(",")]
        b = [float(x) for x in pg_writes.halfvec_text(p_list.dense_vector).strip("[]").split(",")]
        assert all(_float16_ulps(x, y) <= 1.0 for x, y in zip(a, b, strict=True))


def test_pgvector_prepare_accepts_a_row_and_refuses_an_empty_one() -> None:
    _, rows = _points(_seed(), 3, 8)
    assert len(pg_writes.prepare(rows).point_ids) == 3
    empty = VectorPoint(id=rows[0].id, dense_vector=np.zeros(0, dtype=np.float32), payload=rows[0].payload)
    with pytest.raises(PgVectorError, match="no dense vector"):
        pg_writes.prepare([empty])
    with pytest.raises(PgVectorError, match="no dense vector"):
        pg_writes.prepare([VectorPoint(id=rows[0].id, dense_vector=None, payload=rows[0].payload)])
    with pytest.raises(PgVectorError, match="no dense vector"):
        pg_writes.prepare([VectorPoint(id=rows[0].id, dense_vector=[], payload=rows[0].payload)])


def test_redis_float16_overflow_still_raises_for_a_row() -> None:
    """``struct.pack('e')`` refuses a value half precision cannot hold; a row must not turn it into an infinity."""
    with pytest.raises(OverflowError):
        redis_utils.vector_to_bytes([1e6], "FLOAT16")
    with pytest.raises(OverflowError):
        redis_utils.vector_to_bytes(np.asarray([1e6], dtype=np.float32), "FLOAT16")
    assert redis_utils.vector_to_bytes(np.asarray([np.inf], dtype=np.float32), "FLOAT16") == struct.pack("<e", float("inf"))


def test_grpc_points_keep_the_vector_set_grouping_and_repeated_id_order() -> None:
    _, rows = _points(_seed(), 6, 4)
    image = VectorPoint(id=rows[0].id.replace("0", "1", 1), dense_vector=rows[0].dense_vector, sparse_vector=None, payload={"metadata": {"orgId": ORG}})
    mixed = [rows[0], image, rows[1], rows[2]]
    order = [str(p.id.uuid) for p in QdrantUtils.vector_points_to_grpc(mixed)]
    batches = QdrantUtils.vector_points_to_batches(mixed)
    assert order == [i for b in batches for i in b.ids]
    twice = [rows[0], image, rows[0]]  # a repeated id keeps runs, so the later write still wins
    assert [str(p.id.uuid) for p in QdrantUtils.vector_points_to_grpc(twice)] == [rows[0].id, image.id, rows[0].id]
    assert [i for b in QdrantUtils.vector_points_to_batches(twice) for i in b.ids] == [rows[0].id, image.id, rows[0].id]


# --- the Qdrant service: prepare on the vector-wire executor, upsert a prepared batch as is ---------------------


def _service(prefer_grpc: bool = True) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="k", prefer_grpc=prefer_grpc, https=False, timeout=30))
    svc._client_kwargs = {"prefer_grpc": prefer_grpc, "check_compatibility": False}
    svc.client = AsyncMock()
    return svc


@pytest.fixture(autouse=True)
def _traffic() -> Iterator[DownstreamFeedback]:
    reset_vector_traffic()
    feedback = DownstreamFeedback()
    set_default_downstream_feedback(feedback)
    yield feedback
    set_default_downstream_feedback(None)
    reset_vector_traffic()


async def test_proto_build_on_vector_wire_before_permit(monkeypatch: pytest.MonkeyPatch, _traffic: DownstreamFeedback) -> None:
    monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "2")
    svc = _service()
    log: list[tuple[str, str, frozenset[int]]] = []
    real = QdrantUtils.vector_points_to_grpc

    def spy(points: list[VectorPoint]) -> list[Any]:
        log.append(("build", threading.current_thread().name, traffic._in_call.get()))
        return real(points)

    monkeypatch.setattr(QdrantUtils, "vector_points_to_grpc", staticmethod(spy))

    async def upsert(collection_name: str, points: Any) -> rest.UpdateResult:  # noqa: ANN401
        log.append(("send", threading.current_thread().name, traffic._in_call.get()))
        assert isinstance(points[0], grpc.PointStruct)
        return update_result()

    svc.client.upsert = AsyncMock(side_effect=upsert)
    governed = govern_vector_traffic(svc, VectorLane.INDEXING)
    # prepare_points is not wrapped: no lane permit, no _in_call, no slow-call report of its own
    assert "prepare_points" not in vars(governed) and "prepare_points" in traffic._UNGOVERNED_OPS
    assert "upsert_points" in vars(governed)

    _, rows = _points(_seed(), 500, 64)
    gate = traffic.lane_gate(VectorLane.INDEXING)
    assert gate is not None
    for _ in range(3):
        wire = await governed.prepare_points(rows)
        await governed.upsert_points(collection_name="records", points=wire)
    builds = [e for e in log if e[0] == "build"]
    assert len(builds) == 3
    assert all(name.startswith("vector-wire") for _, name, _ in builds), "the build runs on the vector-wire executor"
    assert all(not in_call for _, _, in_call in builds), "the build runs outside any governed call"
    assert [e[0] for e in log] == ["build", "send"] * 3, "each build ends before the call that sends it starts"
    assert gate.timings().acquired == 3, "lane permits equal flushes, not twice that"
    assert _traffic.drain().timeouts == {}


async def test_busy_record_cpu_pool_does_not_make_a_flush_read_as_slow(monkeypatch: pytest.MonkeyPatch, _traffic: DownstreamFeedback) -> None:
    """Two threads of pure-Python work (the record chunker's pool) must not delay the build into the governed call."""
    monkeypatch.setenv(traffic.SLOW_CALL_ENV, "0.5")
    svc = _service()
    svc.client.upsert = AsyncMock(return_value=update_result())
    governed = govern_vector_traffic(svc, VectorLane.INDEXING)
    _, rows = _points(_seed(), 60, 32)
    stop = threading.Event()

    def busy() -> None:
        end = time.monotonic() + 3
        while time.monotonic() < end and not stop.is_set():
            sum(i * i for i in range(20_000))

    pool = [threading.Thread(target=busy, daemon=True) for _ in range(2)]
    for t in pool:
        t.start()
    try:
        for _ in range(20):
            wire = await governed.prepare_points(rows)
            await governed.upsert_points(collection_name="records", points=wire)
    finally:
        stop.set()
        for t in pool:
            t.join(timeout=5)
    assert _traffic.drain().timeouts == {}


async def test_rest_and_non_grpc_prepare_points_return_the_points_unchanged() -> None:
    _, rows = _points(_seed(), 5, 8)
    rest_service = _service(prefer_grpc=False)
    assert await rest_service.prepare_points(rows) is rows
    assert await rest_service.prepare_points([]) == []

    # the interface default is the identity
    assert await IVectorDBService.prepare_points(object.__new__(_Concrete), rows) is rows  # type: ignore[arg-type]


class _Concrete(IVectorDBService):
    def __init__(self) -> None:  # abstract methods are not exercised here
        pass


_Concrete.__abstractmethods__ = frozenset()


def test_wire_executor_is_one_two_thread_pool_named_vector_wire() -> None:
    pool = vector_wire_executor()
    assert pool is vector_wire_executor()
    assert pool._max_workers == 2
    names = {pool.submit(lambda: threading.current_thread().name).result(timeout=10) for _ in range(8)}
    assert all(n.startswith("vector-wire") for n in names)


def test_wire_executor_imports_nothing_from_modules() -> None:
    """The executor sits under ``app/services``; a build helper must never pull ``app/modules`` into the stores."""
    import ast
    from pathlib import Path

    path = Path(traffic.__file__).parent / "wire_executor.py"
    imported = [
        n for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, (ast.Import, ast.ImportFrom))
        for n in ([a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""])
    ]
    assert not [n for n in imported if n.startswith("app.")], imported


# --- the client still accepts what the adapter sends -----------------------------------------------------


class _PointsStub(points_service_pb2_grpc.PointsServicer):
    """An in-process Qdrant points service that records what an Upsert carries."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def Upsert(self, request: Any, context: Any) -> Any:  # noqa: ANN401
        self.requests.append(request)
        result = grpc.UpdateResult(operation_id=1, status=grpc.UpdateStatus.Completed)
        return grpc.PointsOperationResponse(result=result, time=0.0)


async def _serve() -> tuple[Any, int, _PointsStub]:
    server = grpc_aio.server()
    stub = _PointsStub()
    points_service_pb2_grpc.add_PointsServicer_to_server(stub, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    return server, port, stub


@pytest.mark.filterwarnings("error::UserWarning")  # a client that dials 127.0.0.1:6333 for its version check warns: fail on it
async def test_upsert_accepts_grpc_pointstruct_or_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from qdrant_client import AsyncQdrantClient
    from qdrant_client.common import client_warnings

    # the client reports the deprecation once per process: forget that it did, so the test does not depend on what ran before
    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", set())
    # nothing in this test may open a socket to a REST port (the client's version check would, on 6333 if a server runs there)
    import socket

    dialled: list[object] = []
    real_connect = socket.socket.connect

    def connect(self: socket.socket, address: object) -> None:
        dialled.append(address)
        real_connect(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", connect)

    _, rows = _points(_seed(), 4, 16)
    svc = _service()
    wire = await svc.prepare_points(rows)
    assert all(isinstance(p, grpc.PointStruct) for p in wire)
    server, port, stub = await _serve()
    threads_before = set(threading.enumerate())
    client = AsyncQdrantClient(host="127.0.0.1", grpc_port=port, prefer_grpc=True, https=False, timeout=10, check_compatibility=False)
    started = [t for t in threading.enumerate() if t not in threads_before]
    try:
        # the pinned client warns for grpc.PointStruct (and only that) and sends the points unchanged
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            await client.upsert(collection_name="c", points=list(wire[:2]))
        deprecations = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
        assert len(deprecations) == 1 and "grpc.PointStruct" in deprecations[0]
        # no version check against a real host (``check_compatibility=False``): that would warn "Failed to obtain server version"
        assert not [w for w in caught if issubclass(w.category, UserWarning) and not issubclass(w.category, DeprecationWarning)]
        for t in started:  # a version check, if the client made one, runs on a thread of its own: wait for that thread itself
            t.join(timeout=10)
            assert not t.is_alive()
        assert not [a for a in dialled if isinstance(a, tuple) and a[1] in (6333, 6334)], dialled
        assert [p.SerializeToString() for p in stub.requests[0].points] == [p.SerializeToString() for p in wire[:2]]

        # through the service: the same call (the client warned once for the process already)
        svc.client = client
        await svc.upsert_points("c", wire)
        assert [p.SerializeToString() for p in stub.requests[1].points] == [p.SerializeToString() for p in wire]

        # if a client upgrade stops accepting gRPC points, the adapter falls back to a Batch built from the rows
        calls: list[Any] = []

        async def refuse_then_accept(collection_name: str, points: Any, **kw: Any) -> rest.UpdateResult:  # noqa: ANN401
            calls.append(points)
            if isinstance(points, list) and isinstance(points[0], grpc.PointStruct):
                raise TypeError("Unsupported point type")
            return update_result()

        svc.client = AsyncMock()
        svc.client.upsert = AsyncMock(side_effect=refuse_then_accept)
        await svc.upsert_points("c", wire)
        assert isinstance(calls[0][0], grpc.PointStruct) and isinstance(calls[1], rest.Batch)
    finally:
        await client.close()
        await server.stop(0)


async def test_prepared_upserts_leave_the_process_warning_filters_alone() -> None:
    """Concurrent flushes must not save and restore ``warnings.filters`` around an await: that undoes a filter another task installs."""
    svc = _service()
    wire = await svc.prepare_points(_points(_seed(), 2, 8)[1])
    svc.client = AsyncMock()
    flushes = 10
    in_flight = 0
    all_in_flight, filter_installed = asyncio.Event(), asyncio.Event()

    async def slow(collection_name: str, points: Any, **kw: Any) -> rest.UpdateResult:  # noqa: ANN401
        nonlocal in_flight
        in_flight += 1
        if in_flight == flushes:
            all_in_flight.set()
        await filter_installed.wait()  # every upsert is inside its await while the filter goes in
        return update_result()

    svc.client.upsert = AsyncMock(side_effect=slow)

    async def install_a_filter() -> None:
        await all_in_flight.wait()
        warnings.filterwarnings("error", category=RuntimeWarning, message="kept-filter")
        filter_installed.set()

    before = list(warnings.filters)
    try:
        await asyncio.gather(*(svc.upsert_points("c", wire) for _ in range(flushes)), install_a_filter())
        assert any(getattr(f[1], "pattern", "") == "kept-filter" for f in warnings.filters)
    finally:
        warnings.filters[:] = before


async def test_the_grpc_client_test_passes_twice_in_one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    await test_upsert_accepts_grpc_pointstruct_or_falls_back(monkeypatch)
    await test_upsert_accepts_grpc_pointstruct_or_falls_back(monkeypatch)


@pytest.mark.filterwarnings("error::UserWarning")
async def test_the_grpc_size_function_equals_what_a_server_receives(monkeypatch: pytest.MonkeyPatch) -> None:
    """``wire_serialisers.grpc_request_bytes`` (64-character collection, 5 B frame) is the request a gRPC server gets from the real client."""
    from qdrant_client import AsyncQdrantClient
    from qdrant_client.common import client_warnings

    from tests.support import wire_serialisers as ws

    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", {"seen"})
    _, rows = _points(_seed(), 1, 16)
    wire = await _service().prepare_points(rows)
    server, port, stub = await _serve()
    client = AsyncQdrantClient(host="127.0.0.1", grpc_port=port, prefer_grpc=True, https=False, timeout=10, check_compatibility=False)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            await client.upsert(collection_name=ws.COLLECTION_64[:64], points=list(wire))
        assert stub.requests[0].ByteSize() + 5 == ws.grpc_request_bytes(rows)
    finally:
        await client.close()
        await server.stop(0)
