"""The gates of the vector point writer that a developer machine cannot decide, against a real Qdrant on the 4-CPU runner.

Runs only with ``VECTOR_WRITE_PERF=1`` (``perf-vector-write.yml`` sets it and then fails the job on any skip). The store is the one
at ``VECTOR_WRITE_QDRANT_HOST`` / ``_PORT`` / ``_GRPC_PORT``; the cases create and drop their own collection.

Unpaced (the writer must not be slower than the per-batch path it replaces; both arms write the same points to the same store, in
alternating order, and the faster of the two orders is not preferred):
  points per second of the writer >= 1.0 x the per-batch path, at 1, 4 and 16 records;
  time to indexed (writes plus the optimizer settling) <= 1.05 x the per-batch path.
Paced (G-2, G-9): points arrive at ``VECTOR_WRITE_PACE`` (default 1,275) per second:
  the acknowledged rate is >= 0.98 x the pace, and the p95 of a flush is <= 2.5 s.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import numpy as np
import pytest

from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.modules.transformers.vector_budget import vector_budget, wire_slots
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.storage_layout import new_collection_config

pytestmark = [
    pytest.mark.skipif(os.environ.get("VECTOR_WRITE_PERF") != "1", reason="set VECTOR_WRITE_PERF=1 (perf-vector-write.yml does)"),
    pytest.mark.asyncio,
]

DIM = int(os.environ.get("VECTOR_WRITE_DIM", "1536"))
POINTS = int(os.environ.get("VECTOR_WRITE_POINTS", "40000"))
BATCH = 50
PER_RECORD = 5
PACE = float(os.environ.get("VECTOR_WRITE_PACE", "1275"))
PACED_SECONDS = float(os.environ.get("VECTOR_WRITE_PACED_SECONDS", "40"))
OUT = Path(os.environ.get("VECTOR_WRITE_PERF_OUT", "vector_write_gates.jsonl"))
RATIO_FLOOR = 1.0
TIDX_CEILING = 1.05


def _config() -> QdrantConfig:
    return QdrantConfig(
        host=os.environ.get("VECTOR_WRITE_QDRANT_HOST", "localhost"),
        port=int(os.environ.get("VECTOR_WRITE_QDRANT_PORT", "6333")),
        grpc_port=int(os.environ.get("VECTOR_WRITE_QDRANT_GRPC_PORT", "6334")),
    )


def _points(record: int, start: int, n: int, rng: np.random.Generator) -> list[VectorPoint]:
    rows = rng.standard_normal((n, DIM)).astype(np.float32)
    return [
        VectorPoint(
            id=f"{record:08x}-0000-4000-8000-{start + i:012x}",
            dense_vector=rows[i].tolist(),
            payload={"page_content": f"block {start + i} of record {record}", "metadata": {"orgId": "o", "virtualRecordId": f"v{record}", "blockId": f"b{start + i}"}},
        )
        for i in range(n)
    ]


async def _store(name: str) -> QdrantService:
    svc = QdrantService(_config())
    await svc.connect()
    if await svc.collection_exists(name):
        await svc.delete_collection(name)
    await svc.create_collection(collection_name=name, config=new_collection_config(DIM, enable_sparse=False))
    return svc


async def _settle(svc: QdrantService, name: str, limit_s: float = 300.0) -> None:
    # Polled every 0.1 s: the time-to-indexed margin (5% of about 24 s) is about 1 s, so a 1 s poll would decide the assertion.
    import urllib.request

    cfg = _config()
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < limit_s:
        with urllib.request.urlopen(f"http://{cfg.host}:{cfg.port}/collections/{name}", timeout=30) as r:
            info = json.loads(r.read())["result"]
        if info["status"] == "green" and info.get("optimizer_status") == "ok":
            return
        await asyncio.sleep(0.1)


async def _write(arm: str, records: int, name: str) -> dict:
    svc = await _store(name)
    rng = np.random.default_rng(7)
    per = POINTS // records
    lat: list[float] = []
    orig = svc.upsert_points

    async def timed(**kw: object) -> None:
        t = time.perf_counter()
        await orig(**kw)
        lat.append(time.perf_counter() - t)

    svc.upsert_points = timed  # type: ignore[method-assign]

    async def batch_path(record: int) -> None:
        sem = asyncio.Semaphore(PER_RECORD)

        async def one(start: int) -> None:
            async with sem:
                await svc.upsert_points(collection_name=name, points=_points(record, start, min(BATCH, per - start), rng))

        await asyncio.gather(*[one(s) for s in range(0, per, BATCH)])

    async def writer_path(record: int) -> None:
        sem = asyncio.Semaphore(PER_RECORD)
        async with PointWriter(svc, name, dims=DIM) as w:
            async def one(start: int) -> None:
                async with sem:
                    pts = _points(record, start, min(BATCH, per - start), rng)
                    rows = np.asarray([p.dense_vector for p in pts], dtype=np.float32)
                    for p, row in zip(pts, rows, strict=True):
                        p.dense_vector = row
                    await w.push(pts, [None] * len(pts), None, PrecisionKey(None, None, False))

            await asyncio.gather(*[one(s) for s in range(0, per, BATCH)])
            await w.drain()

    path = writer_path if arm == "writer" else batch_path
    t0 = time.perf_counter()
    await asyncio.gather(*[path(r) for r in range(records)])
    wall = time.perf_counter() - t0
    await _settle(svc, name)
    tidx = time.perf_counter() - t0
    await svc.delete_collection(name)
    await svc.disconnect()
    assert vector_budget().held == 0 and wire_slots().in_use == 0
    return {"arm": arm, "records": records, "points": per * records, "wall_s": round(wall, 2), "points_per_s": round(per * records / wall),
            "time_to_indexed_s": round(tidx, 1), "upserts": len(lat), "flush_p95_ms": round(1000 * float(np.percentile(lat, 95)), 1)}


def _emit(row: dict) -> None:
    with OUT.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row)


@pytest.mark.parametrize("records", [1, 4, 16])
async def test_the_writer_is_not_slower_than_the_per_batch_path(records: int) -> None:
    # Warm the store and the process once, then two alternations so neither arm always runs on the colder one.
    await _write("batch", 1, "vw_warm")
    rows = {"batch": [], "writer": []}
    for arm in ("batch", "writer", "writer", "batch"):
        rows[arm].append(await _write(arm, records, f"vw_{arm}_{records}"))
    for arm_rows in rows.values():
        for r in arm_rows:
            _emit(r)
    best = {arm: max(r["points_per_s"] for r in rs) for arm, rs in rows.items()}
    tidx = {arm: min(r["time_to_indexed_s"] for r in rs) for arm, rs in rows.items()}
    assert best["writer"] >= RATIO_FLOOR * best["batch"], f"writer {best['writer']} points/s against {best['batch']} at {records} records"
    assert tidx["writer"] <= TIDX_CEILING * tidx["batch"], f"time to indexed {tidx['writer']} s against {tidx['batch']} s at {records} records"


@pytest.mark.parametrize("records", [1, 4])
async def test_paced_writes_keep_up_and_flushes_stay_fast(records: int) -> None:
    name = f"vw_paced_{records}"
    svc = await _store(name)
    rng = np.random.default_rng(11)
    lat: list[float] = []
    orig = svc.upsert_points

    async def timed(**kw: object) -> None:
        t = time.perf_counter()
        await orig(**kw)
        lat.append(time.perf_counter() - t)

    svc.upsert_points = timed  # type: ignore[method-assign]
    acked = 0
    per_record_rate = PACE / records
    deadline = time.perf_counter() + PACED_SECONDS

    async def record(r: int) -> None:
        nonlocal acked
        async with PointWriter(svc, name, dims=DIM, on_ack=None) as w:
            start = 0
            next_at = time.perf_counter()
            while time.perf_counter() < deadline:
                pts = _points(r, start, BATCH, rng)
                rows = np.asarray([p.dense_vector for p in pts], dtype=np.float32)
                for p, row in zip(pts, rows, strict=True):
                    p.dense_vector = row
                await w.push(pts, [None] * BATCH, None, PrecisionKey(None, None, False))
                start += BATCH
                next_at += BATCH / per_record_rate
                await asyncio.sleep(max(0.0, next_at - time.perf_counter()))
            await w.drain()
            acked += start

    t0 = time.perf_counter()
    await asyncio.gather(*[record(r) for r in range(records)])
    wall = time.perf_counter() - t0
    await svc.delete_collection(name)
    await svc.disconnect()
    row = {"arm": "paced", "records": records, "pace": PACE, "acked_per_s": round(acked / wall), "flush_p95_ms": round(1000 * float(np.percentile(lat, 95)), 1)}
    _emit(row)
    assert acked / wall >= 0.98 * PACE, row
    assert float(np.percentile(lat, 95)) <= 2.5, row
