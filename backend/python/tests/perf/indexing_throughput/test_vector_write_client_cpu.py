"""The writer must cost the client less CPU per point than the per-batch path it replaces (no store, no Docker).

Both paths run through the real ``QdrantService`` with the gRPC ``Upsert`` stub replaced by "serialise the request, acknowledge", so
what is measured is the client's own work: building the messages, serialising them, and (for the writer) turning the provider's lists
into float32 rows, sizing and flushing. The unpaced throughput of a record is one Python core in both paths (client CPU / wall is
1.0), so points per second is the inverse of this number; a real store adds the same 0.2-0.4 s to both.

Points are generated before the timed region and share a pool of vectors, so the arms differ only in the path. ``process_time`` counts
every thread (the writer builds its messages on the ``vector-wire`` thread).

Each timed region starts and ends with a full garbage collection, so an arm pays for exactly the garbage it made: without that, the
objects the per-batch path leaves behind are collected during the next arm and charged to it (a writer run right after a per-batch run
measured 0.07 s more at 384-d than one right after another writer run). The arms run as pairs in alternating order, and the gate is
the paired rule of ``w1_ab.decide``: per pair, the margin is ``ceiling * per-batch CPU - writer CPU``, and the cell passes only when
the mean margin minus two standard errors is above zero.
"""

from __future__ import annotations

import asyncio
import gc
import time

import numpy as np
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import grpc as qgrpc

from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.modules.transformers.vector_budget import vector_budget, wire_slots
from app.modules.transformers.vectorstore import _float32_rows
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from tests.perf.indexing_throughput.w1_ab import PAIRS, decide

# Twelve timed arms per cell (six pairs), each bracketed by full collections: up to about 30 s on a laptop and about twice
# that on a hosted runner, above the 30 s default meant for unit tests. Six cells at this bound still fit the job's 20 minutes.
pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]

POINTS = {384: 36_000, 1536: 12_000, 3072: 12_000}  # the 384-d cell is cheap per point, so it gets three times the points: a total of about 0.6 s CPU
BATCH = 50
PER_RECORD = 5
#: dimensions -> the most CPU the writer may use relative to the per-batch path
# The paired rule passes a cell only when the writer is below its ceiling by more than two standard errors, so a ceiling sits
# between what the writer costs and the regression this gate exists for (the double conversion: 1.37x at 384-d, 1.44x at 1536-d).
# Measured over six pairs: about 1.0 at 384-d, where the payload rather than the vector dominates, and 0.80-0.87 at 1536-d and
# 0.65-0.75 at 3072-d. Ceilings closer to those (1.10 and 0.90) left the cell to runner noise.
CEILING = {384: 1.20, 1536: 1.00, 3072: 1.00}
_ACK = qgrpc.UpdateResult(operation_id=1, status=qgrpc.UpdateStatus.Completed)


def _service() -> QdrantService:
    svc = QdrantService(QdrantConfig(host="localhost", port=9, grpc_port=9))
    svc.client = AsyncQdrantClient(host="localhost", port=9, grpc_port=9, prefer_grpc=True, check_compatibility=False)
    remote = svc.client._client
    _ = remote.grpc_points
    for stub in remote._grpc_points_client_pool:
        async def upsert(request: qgrpc.UpsertPoints, *_a: object, **_k: object) -> object:  # serialise as the channel would, then acknowledge
            request.SerializeToString()
            await asyncio.sleep(0)
            return type("Ack", (), {"result": _ACK})

        stub.Upsert = upsert
    return svc


def _make_points(dim: int, records: int) -> list[list[VectorPoint]]:
    rng = np.random.default_rng(20261208)
    pool = rng.standard_normal((400, dim)).astype(np.float32).tolist()
    text = "a sentence of about the usual size for one block of an indexed document " * 4
    return [
        [
            VectorPoint(
                id=f"{r:08x}-0000-4000-8000-{i:012x}", dense_vector=pool[i % len(pool)],
                payload={"page_content": text, "metadata": {"orgId": "o", "virtualRecordId": f"v{r}", "blockId": f"b{i}", "isBlock": True}},
            )
            for i in range(POINTS[dim] // records)
        ]
        for r in range(records)
    ]


async def _cpu(arm: str, dim: int, records: int, data: list[list[VectorPoint]]) -> float:
    svc = _service()

    async def batch_path(points: list[VectorPoint]) -> None:
        sem = asyncio.Semaphore(PER_RECORD)

        async def one(start: int) -> None:
            async with sem:
                await svc.upsert_points(collection_name="c", points=points[start:start + BATCH])

        await asyncio.gather(*[one(s) for s in range(0, len(points), BATCH)])

    async def writer_path(points: list[VectorPoint]) -> None:
        sem = asyncio.Semaphore(PER_RECORD)
        async with PointWriter(svc, "c", dims=dim) as w:
            async def one(start: int) -> None:
                async with sem:
                    chunk = [VectorPoint(id=p.id, dense_vector=p.dense_vector, payload=p.payload) for p in points[start:start + BATCH]]
                    rows = _float32_rows([p.dense_vector for p in chunk])
                    for p, row in zip(chunk, rows, strict=True):
                        p.dense_vector = row
                    await w.push(chunk, [None] * len(chunk), None, PrecisionKey(None, None, False))

            await asyncio.gather(*[one(s) for s in range(0, len(points), BATCH)])
            await w.drain()

    path = writer_path if arm == "writer" else batch_path
    gc.collect()
    t0 = time.process_time()
    await asyncio.gather(*[path(points) for points in data])
    gc.collect()
    cpu = time.process_time() - t0
    assert vector_budget().held == 0 and wire_slots().in_use == 0
    return cpu


@pytest.mark.parametrize("records", [1, 16])
@pytest.mark.parametrize("dim", sorted(CEILING))
async def test_the_writer_costs_the_client_less_cpu_than_the_per_batch_path(dim: int, records: int) -> None:
    data = _make_points(dim, records)
    await _cpu("batch", dim, 1, _make_points(dim, 1)[:1])  # warm the process (imports, first channel)
    margins: list[float] = []
    ratios: list[float] = []
    for pair in range(PAIRS):
        order = ("batch", "writer") if pair % 2 == 0 else ("writer", "batch")
        cpu = {arm: await _cpu(arm, dim, records, data) for arm in order}
        margins.append(CEILING[dim] * cpu["batch"] - cpu["writer"])
        ratios.append(cpu["writer"] / cpu["batch"])
    verdict = decide(margins, materiality=0.0)
    summary = (
        f"{dim}-d, {records} record(s): writer/per-batch CPU ratios {', '.join(f'{r:.2f}' for r in ratios)}; "
        f"margin to the {CEILING[dim]}x ceiling {verdict.mean:.3f} s, SE {verdict.se:.3f} s"
    )
    print(summary)
    assert verdict.outcome == "pass", f"{verdict.reason}: {summary}"
