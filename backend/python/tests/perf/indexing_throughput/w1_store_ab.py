"""W1 store-level A/B: does rewriting a record's membership after its write cost the vector store measurable CPU?

Arm *off* (today): after each record's ingest, the production membership ``set_payload`` filtered on {orgId, virtualRecordId}.
Arm *on*: no rewrite. Both arms ingest the same 40 records x 2,500 points x 1,536-d, 4 records in flight, 50-point batches, into a fresh
production-config collection. CPU is counted from the first call until the collection is green AND the container is idle
(< 0.05 CPU-s/s for 4 s in a row), minus the idle rate times that settle time. The rule, pair validity and the disk guard are
``w1_ab`` (pure functions, tested at T0), so this driver holds no gate logic of its own.

Needs a Qdrant container it may read stats of. Usage, from ``backend/python``:
    python -m tests.perf.indexing_throughput.w1_store_ab --port 6333 --grpc-port 6334 --container NAME --out rows.jsonl
The last line printed is ``W1 A/B RESULT: pass|fail|not_decided (...)``. Exit 0 when the rule decided or ran out of valid pairs,
non-zero when the run itself failed (disk guard, preflight, a collection that never settled).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from tests.perf.indexing_throughput import vector_write_harness as h
from tests.perf.indexing_throughput import w1_ab

if TYPE_CHECKING:
    from app.services.vector_db.interface.vector_db import IVectorDBService

PAYLOAD = {"connectorIds": ["conn-1"], "recordGroupIds": ["rg-1", "rg-2"]}
DISK_PATH = "/System/Volumes/Data" if sys.platform == "darwin" else "/"


def free_gb() -> float:
    return shutil.disk_usage(DISK_PATH).free / 1e9


def loads() -> tuple[float, float]:
    one, five, _ = os.getloadavg()
    return round(one, 2), round(five, 2)


def _docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=60).strip()


def storage_mib(container: str) -> int | None:
    try:
        return int(
            _docker("exec", container, "du", "-sm", "/qdrant/storage").split()[0]
        )
    except Exception:
        return None


async def wait_quiet(limit_s: float) -> float:
    """Wait for the one-minute load to be at or under the pair limit before an arm starts; the pair is still judged on its readings."""
    t0 = time.monotonic()
    while loads()[0] > w1_ab.LOAD_LIMIT and time.monotonic() - t0 < limit_s:  # noqa: ASYNC110 - polls the OS load average, which has no event
        await asyncio.sleep(15)
    return round(time.monotonic() - t0, 1)


async def through_settle(
    b: h.QdrantBench, name: str, container: str, limit_s: float = 300.0
) -> tuple[float, float]:
    """Seconds until green and idle, and the idle rate of that last quiet window."""
    t0 = time.monotonic()
    calm, last, rates = 0, h.container_cpu_s(container), []
    while time.monotonic() - t0 < limit_s:
        await asyncio.sleep(1.0)
        now = h.container_cpu_s(container)
        rate, last = now - last, now
        info = b.collection_info(name)
        ok = (
            info["status"] == "green"
            and info.get("optimizer_status") == "ok"
            and rate < 0.05
        )
        calm = calm + 1 if ok else 0
        rates = [*rates, rate][-4:]
        if calm >= 4:
            return time.monotonic() - t0, sum(rates) / len(rates)
    raise TimeoutError(f"collection {name} not green and idle within {limit_s}s")


async def run_arm(
    b: h.QdrantBench,
    svc: IVectorDBService,
    recs: list[h.Prepared],
    container: str,
    arm: str,
    cell: int,
    guard: w1_ab.DiskGuard,
) -> dict:
    name = f"w1ab_{cell}"
    await b.create(svc, name)
    sem = asyncio.Semaphore(4)
    calls = {"set_payload": 0, "points_rewritten": 0}

    async def one(p: h.Prepared) -> None:
        async with sem:
            await b.ingest(svc, name, p)
            if arm == "off":
                flt = await svc.filter_collection(
                    must={"orgId": h.ORG, "virtualRecordId": p.spec.vrid}
                )
                await svc.set_payload(name, PAYLOAD, flt)
                calls["set_payload"] += 1
                calls["points_rewritten"] += len(p.ids)

    async def disk_watch() -> None:
        while True:
            await asyncio.sleep(30)
            if not guard.check():
                raise RuntimeError("disk_stop")

    watcher = asyncio.create_task(disk_watch())
    l1b, l5b = loads()
    free_before = free_gb()
    c0, t0 = h.container_cpu_s(container), time.monotonic()
    try:
        await asyncio.gather(*[one(p) for p in recs])
        ingest_cpu, ingest_wall = (
            h.container_cpu_s(container) - c0,
            time.monotonic() - t0,
        )
        settle_s, idle = await through_settle(b, name, container)
        total_cpu = h.container_cpu_s(container) - c0
    finally:
        watcher.cancel()
    n = sum(len(p.ids) for p in recs)
    l1a, l5a = loads()
    info = b.collection_info(name)
    row = {
        "cell": "arm",
        "arm": arm,
        "points": n,
        "qdrant_cpu_s_per_1k": round(1000 * (total_cpu - idle * settle_s) / n, 4),
        "total_cpu_s": round(total_cpu, 2),
        "ingest_cpu_s": round(ingest_cpu, 2),
        "ingest_wall_s": round(ingest_wall, 1),
        "settle_s": round(settle_s, 1),
        "idle_rate_cpu_s_per_s": round(idle, 4),
        "set_payload_calls": calls["set_payload"],
        "points_rewritten": calls["points_rewritten"],
        "load1_before": l1b,
        "load5_before": l5b,
        "load1_after": l1a,
        "load5_after": l5a,
        "disk_free_before_gb": round(free_before, 1),
        "disk_free_after_gb": round(free_gb(), 1),
        "storage_du_mib": storage_mib(container),
        "indexed_vectors": info.get("indexed_vectors_count"),
        "segments": info.get("segments_count"),
        "oom_killed": _docker("inspect", "-f", "{{.State.OOMKilled}}", container)
        == "true",
    }
    await svc.delete_collection(name)
    return row


def _emit(path: Path, row: dict) -> None:
    row["t"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, sort_keys=True, default=str)
    with path.open("a") as fh:
        fh.write(line + "\n")
    print(line, flush=True)


def result_line(decision: dict) -> str:
    detail = {
        k: decision[k]
        for k in ("reason", "valid_pairs", "mean", "se", "deltas")
        if k in decision
    }
    return f"W1 A/B RESULT: {decision['result']} ({json.dumps(detail, sort_keys=True)})"


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--grpc-port", type=int, required=True)
    ap.add_argument("--container", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--records", type=int, default=40)
    ap.add_argument("--per", type=int, default=2500)
    ap.add_argument("--seed", type=int, default=20261208)
    ap.add_argument("--quiet-wait-s", type=float, default=600.0)
    ap.add_argument("--max-wall-s", type=float, default=7200.0)
    a = ap.parse_args(argv)
    need = w1_ab.disk_budget_gb(2 * w1_ab.PAIRS, 4)
    if free_gb() < need:
        _emit(
            a.out,
            {
                "cell": "preflight",
                "result": "disk_budget_not_met",
                "need_gb": need,
                "free_gb": round(free_gb(), 1),
            },
        )
        return 3
    guard = w1_ab.DiskGuard(free_gb)
    b = h.QdrantBench(a.host, a.port, a.grpc_port)
    corpus = h.Corpus(dim=b.dim, seed=a.seed)
    recs = [
        h.prepare(corpus, h.Spec(h.ORG, f"w1-rv-{r}", a.per, first_index=r * a.per))
        for r in range(a.records)
    ]
    svc = await b.connect()
    started, deltas, cell, pair, retries = time.monotonic(), [], 0, 0, 0
    _emit(
        a.out,
        {
            "cell": "series_start",
            "disk_budget_gb": need,
            "free_gb": round(free_gb(), 1),
            "load": loads(),
            "seed": a.seed,
        },
    )

    def finish(decision: dict) -> int:
        _emit(a.out, {"cell": "decision", **decision})
        print(result_line(decision), flush=True)
        return 0

    while True:
        if time.monotonic() - started > a.max_wall_s:
            return finish(
                {
                    "result": "not_decided",
                    "reason": "max_wall_s",
                    "valid_pairs": len(deltas),
                }
            )
        order = ["off", "on"] if pair % 2 == 0 else ["on", "off"]
        rows: dict[str, dict] = {}
        for arm in order:
            if not guard.check():
                _emit(
                    a.out,
                    {
                        "cell": "decision",
                        "result": "disk_stop",
                        "free_gb": guard.last_free_gb,
                        "valid_pairs": len(deltas),
                    },
                )
                print("W1 A/B RESULT: disk_stop", flush=True)
                return 4
            waited = await wait_quiet(a.quiet_wait_s)
            row = await run_arm(b, svc, recs, a.container, arm, cell, guard)
            row.update(
                pair=pair,
                order="".join(o[1] for o in order),
                cell_index=cell,
                quiet_wait_s=waited,
            )
            rows[arm] = row
            _emit(a.out, row)
            cell += 1
        valid = w1_ab.pair_valid(
            [rows[o][k] for o in order for k in ("load1_before", "load1_after")]
        )
        action = w1_ab.pair_action(valid, retries)
        delta = round(
            rows["off"]["qdrant_cpu_s_per_1k"] - rows["on"]["qdrant_cpu_s_per_1k"], 4
        )
        _emit(
            a.out,
            {
                "cell": "pair",
                "pair": pair,
                "valid": valid,
                "action": action,
                "delta_cpu_s_per_1k": delta,
                "retries_used": retries,
            },
        )
        if action == "not_decided":
            return finish(
                {
                    "result": "not_decided",
                    "reason": "retries_exhausted",
                    "valid_pairs": len(deltas),
                }
            )
        if action == "retry":
            retries += 1
            continue
        retries, pair = 0, pair + 1
        deltas.append(delta)
        d = w1_ab.run_sequence(deltas)
        if d.outcome != "continue":
            return finish(
                {
                    "result": d.outcome,
                    "reason": d.reason,
                    "valid_pairs": d.pairs,
                    "deltas": deltas,
                    "mean": d.mean,
                    "se": d.se,
                    "materiality": w1_ab.MATERIALITY,
                }
            )


if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    sys.exit(asyncio.run(main()))
