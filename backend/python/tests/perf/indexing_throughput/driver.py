# ruff: noqa: ANN202, ANN401, RUF100
"""Embedding-throughput driver: production ``VectorStore`` record processing in P OS processes against the fake provider.

What runs in each indexing process is production code: ``VectorStore._build_embedding_model`` builds the configured provider
client (provider ``openAI`` with a custom endpoint is ``langchain_openai.OpenAIEmbeddings`` with ``max_retries=0``) and probes
its dimension through the ``EmbeddingGateway``; ``VectorStore._process_document_chunks`` then runs each record as indexing does
(50 documents / 100k chars per batch, ``asyncio.Semaphore(5)`` per record, ``_embed_documents_with_retry`` with the gateway's 3
attempts, Retry-After, the process retry budget, BM25 sparse through fastembed). The vector database and the graph are stubs
(every upsert is accepted at once, every record exists), so only embedding is measured.

``records[k]`` records are embedded at once in process ``k`` (one slot per record; a slot takes the next record when one ends)
for ``duration`` seconds. A failed record keeps its slot idle for the broker's first requeue backoff (15 s) so a failure storm
is not counted faster than production would produce it. A record is 2,500 documents (one 50-page part: 6 sentence points and
1 block point per block, about 20 tokens per point). ``Scenario.fixed_records`` runs one slot through that many records and
stops (the parity runs).

Processes build their model and warm up first, then wait for a go signal, so the provider's limits and counters start when all
of them are ready. The parent starts the fake provider, spawns the processes (plus a query process when the scenario has
queries), collects one JSON line from each, and returns one result row with the provider's per-second timeline.

    python -m tests.perf.indexing_throughput.driver --scenario t1e --duration 90   # from backend/python
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import logging
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

from app.services.vector_db.interface.vector_db import IVectorDBService
from tests.perf.indexing_throughput import gates
from tests.perf.indexing_throughput.scenarios import PARITY, SCENARIOS, Scenario

PYTHON_ROOT = Path(__file__).resolve().parents[3]
FAILED_RECORD_BACKOFF_S = 15.0  # app.services.messaging.config.RETRY_BACKOFF_BASE_SECONDS (first requeue)
READY_TIMEOUT_S = 300.0
_WORDS = (
    "the of and to in is for on that with as by this are from be at or an it which not have has its their was "
    "data system model index vector record report page section table figure result process value method policy "
    "service client revenue quarter growth contract term clause party agreement payment invoice schedule "
    "risk control audit compliance review request response network storage compute cluster node shard segment "
    "embedding retrieval search query document block sentence summary context source owner manager team project"
).split()


def all_scenarios() -> dict[str, Scenario]:
    return {**SCENARIOS, **{f"parity-{k}": v for k, v in PARITY.items()}}


# --------------------------------------------------------------------------------------------------------------------
# Small shared helpers
# --------------------------------------------------------------------------------------------------------------------

def http_json(url: str, body: dict | None = None, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None for no samples."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(q / 100.0 * len(ordered)) - 1))
    return ordered[rank]


def _text(rng, chars: int) -> str:
    out: list[str] = []
    n = 0
    while n < chars:
        w = _WORDS[int(rng.integers(0, len(_WORDS)))]
        out.append(w)
        n += len(w) + 1
    return " ".join(out).capitalize() + "."


def _records(seed: int, docs_per_record: int):
    import numpy as np
    from langchain_core.documents import Document

    rng = np.random.default_rng(seed)
    n = 0
    while True:
        vrid = f"vrid-{seed}-{n}"
        docs = []
        for i in range(docs_per_record):
            block = i // 7
            is_block = i % 7 == 6
            text = _text(rng, int(rng.integers(200, 450)) if is_block else int(rng.lognormal(3.6, 0.5)))
            docs.append(Document(page_content=text, metadata={
                "virtualRecordId": vrid, "blockId": f"{vrid}-b{block}", "blockIndex": block, "orgId": "org-bench",
                "isBlockGroup": False, "blockType": "text", "isBlock": is_block,
            }))
        yield f"rec-{seed}-{n}", docs
        n += 1


# --------------------------------------------------------------------------------------------------------------------
# Child processes
# --------------------------------------------------------------------------------------------------------------------

class _Graph:
    async def get_document(self, key: str, collection: str, raise_on_error: bool = False) -> dict:
        return {"_key": key, "orgId": "org-bench", "isActive": True}


class _Vectors(IVectorDBService):
    """Accepts every write at once: the embedding loop is what is measured. The interface's own defaults (``wire_costs``,
    ``prepare_points``, ...) answer the rest, so a method the store starts calling is the real one, not a missing attribute."""

    def __init__(self, capabilities: Any) -> None:
        self._caps = capabilities
        self.points = 0

    def get_capabilities(self) -> Any:
        return self._caps

    async def upsert_points(self, collection_name: str, points: list, batch_size: int = 500) -> None:
        self.points += len(points)


_Vectors.__abstractmethods__ = frozenset()  # the methods it does not define raise NotImplementedError when called


class _Config:
    """KV stub: nothing pinned, nothing configured beyond the model handed in."""

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:
        return default


def _wait_for(path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"no {path.name} after {timeout}s")
        time.sleep(0.05)


def _governed(vectors: Any) -> Any:
    """The vector store behind the production traffic governor when this tree has one, else as it is.

    The driver is the same file in every tree that carries the harness, and not every tree has the governor: a missing
    module must not stop the embedding cases, so the store then runs ungoverned (the embedding numbers do not pass through it).
    """
    try:
        from app.services.vector_db.traffic import VectorLane, govern_vector_traffic
    except ImportError:
        return vectors
    return govern_vector_traffic(vectors, VectorLane.INDEXING)


async def _build_store(sc: Scenario, server: str, model: str):
    """The production ``VectorStore`` pointed at the fake provider, built while the provider enforces nothing."""
    if limiter_bound(sc) and not os.environ.get("EMBED_PERF_REDIS_URL"):
        raise RuntimeError(f"a limited row needs EMBED_PERF_REDIS_URL: without the shared store it would run unlimited ({sc})")
    logging.getLogger().setLevel(logging.ERROR)
    from app.modules.transformers import vectorstore as vsmod
    from app.services.vector_db.collection_registry import CollectionRegistry
    from app.services.vector_db.qdrant.qdrant import _QDRANT_CAPABILITIES

    vectors = _governed(_Vectors(_QDRANT_CAPABILITIES))
    # specced on the real class: a method the store starts calling is there (a no-op), not an AttributeError in every child
    registry = create_autospec(CollectionRegistry, instance=True, strategy=None, manifest_store=None, list_managed_collections=None)
    vs = vsmod.VectorStore(logging.getLogger("embed-bench"), _Config(), _Graph(), registry, vectors)
    config = {"provider": sc.provider, "isDefault": True, "configuration": {
        "model": model, "apiKey": "sk-bench-not-a-key", "endpoint": f"{server}/v1"}}
    redis_url = os.environ.get("EMBED_PERF_REDIS_URL")
    if limiter_bound(sc):
        # What the indexing service does: bind the fleet store and the home loop at start-up, then read the AI-model settings
        # (the configured limit is applied when they are read). A tree without the limiter runs the unlimited, pre-limiter behaviour.
        await _bind_limiter_store(redis_url)
        config["configuration"]["rateLimit"] = {"requestsPerMinute": int(sc.rpm), "tokensPerMinute": int(sc.tpm)}

        async def load(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {"embedding": [config]}

        async def placement(*_a: Any, **_k: Any) -> None:
            return None

        vsmod.load_ai_models, vsmod.require_embeddings_placement = load, placement
        await vs.get_embedding_model_instance()
    else:
        await vs._build_embedding_model([config], "bench")
    return vs, vsmod


def limiter_bound(sc: Scenario) -> bool:
    """Whether this run limits the provider's key: a limited scenario in a tree that has the limiter."""
    return not sc.unlimited_provider and gates.limiter_in_tree()


async def _bind_limiter_store(url: str) -> None:
    import redis.asyncio as aioredis
    from app.services.llm_gateway.rate_bucket import set_home_loop

    from app.services.llm_gateway.fleet_redis import FleetRedis, bind_fleet_redis

    set_home_loop(asyncio.get_running_loop())
    clients: dict[int, Any] = {}

    def client() -> Any:
        loop = asyncio.get_running_loop()
        c = clients.get(id(loop))
        if c is None:
            c = clients[id(loop)] = aioredis.from_url(url)
        return c

    bind_fleet_redis(FleetRedis(client, os.environ.get("EMBED_PERF_REDIS_NS", "perf")))


def _s1_probes(sc: Scenario) -> dict[str, Any]:
    """What a limiter would add to the process: ``limiter_present`` is whether the tree has one, ``limiter_bound`` whether this run
    limited the key with it. A limited row with ``limiter_bound`` False measured the unlimited, pre-limiter code."""
    import importlib.util

    present = importlib.util.find_spec("app.services.llm_gateway.rate_bucket") is not None
    return {"limiter_present": present, "limiter_bound": limiter_bound(sc), "limiter_store_calls": 0, "reserve_calls": 0}


async def child_index(sc: Scenario, k: int, server: str, duration: float, sync_dir: Path, seed: int) -> dict[str, Any]:
    from app.services.vector_db.collection_epoch import Fence
    from app.utils.aimodels import is_local_cpu_embedding_provider

    vs, vsmod = await _build_store(sc, server, "text-embedding-3-small")
    facts = {
        "provider_class": type(vs.dense_embeddings).__name__,
        "local_cpu_path": is_local_cpu_embedding_provider(vs.embedding_provider, vs.embedding_endpoint),
        "batches_by_tokens": vs._batches_by_tokens(),
        "per_record_concurrency": vsmod._DEFAULT_CONCURRENCY_LIMIT,
        "docs_per_batch": vsmod._DEFAULT_DOCUMENT_BATCH_SIZE,
        "max_attempts": vsmod._EMBEDDING_BATCH_MAX_ATTEMPTS,
        "sparse": vs._sparse_embedder is not None,
        "embedding_size": vs.embedding_size,
        **_s1_probes(sc),
    }
    fence = Fence("bench", "t0")
    # Warm the sparse model and the HTTP pool outside the measured run.
    _, docs = next(_records(999, 100))
    await vs._process_document_chunks(docs, "warm", "bench", fence=fence)
    (sync_dir / f"ready.{k}").write_text("ok")
    await asyncio.to_thread(_wait_for, sync_dir / "go", READY_TIMEOUT_S)

    done: collections.Counter = collections.Counter()
    reasons: collections.Counter = collections.Counter()
    # Successful runs per record id. A failed record is not run again here (there is no redelivery path yet), so this
    # is at most 1 for now; it only counts a record handed back once the driver gains that path.
    deliveries: collections.Counter = collections.Counter()
    record_s: list[float] = []
    n_slots = 1 if sc.fixed_records else sc.records[k]
    stop = time.monotonic() + duration

    async def slot(i: int) -> None:
        for rid, docs in _records(seed * 1000 + k * 100 + i, sc.docs_per_record):
            if sc.fixed_records:
                if done["completed"] + done["failed"] >= sc.fixed_records:
                    return
            elif time.monotonic() >= stop:
                return
            t = time.monotonic()
            try:
                await vs._process_document_chunks(docs, rid, "bench", fence=fence)
                done["completed"] += 1
                deliveries[rid] += 1
                record_s.append(time.monotonic() - t)
            except Exception as e:
                done["failed"] += 1
                cause = e.__cause__ or e
                reasons[f"{type(e).__name__}<-{type(cause).__name__}"] += 1
                # The broker hands a failed record back after 15 s; the slot is free meanwhile, but this driver
                # keeps its records in flight, so it waits.
                await asyncio.sleep(FAILED_RECORD_BACKOFF_S)

    t0 = time.monotonic()
    cpu0 = time.process_time()
    tasks = [asyncio.create_task(slot(i)) for i in range(n_slots)]
    if tasks:
        await asyncio.wait(tasks, timeout=None if sc.fixed_records else max(0.0, stop - time.monotonic()))
    else:
        await asyncio.sleep(max(0.0, stop - time.monotonic()))
    in_flight = sum(1 for t in tasks if not t.done())
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    wall = time.monotonic() - t0
    return {
        "role": "index", "index": k, "facts": facts, "records": n_slots,
        "completed": done["completed"], "failed": done["failed"], "cut_at_end": in_flight,
        "failure_reasons": dict(reasons), "record_s": record_s, "wall_s": round(wall, 2),
        "deliveries": {"records": len(deliveries), "max_per_record": max(deliveries.values(), default=0)},
        "client_cpu_pct": round(100 * (time.process_time() - cpu0) / wall, 1) if wall > 0 else None,
    }


async def child_query(sc: Scenario, server: str, duration: float, sync_dir: Path, seed: int) -> dict[str, Any]:
    """Queries at a fixed rate (open loop) through the production client, on the same provider and key as indexing."""
    import numpy as np

    vs, _ = await _build_store(sc, server, "query-text-embedding-3-small")
    period = 60.0 / (sc.query_rpm_frac * sc.rpm)
    (sync_dir / "ready.query").write_text("ok")
    await asyncio.to_thread(_wait_for, sync_dir / "go", READY_TIMEOUT_S)
    rng = np.random.default_rng(seed)
    lat: list[float] = []
    errors: collections.Counter = collections.Counter()
    pending: set[asyncio.Task] = set()

    async def one(text: str) -> None:
        t = time.monotonic()
        try:
            await vs.dense_embeddings.aembed_query(text)
            lat.append(time.monotonic() - t)
        except Exception as e:
            errors[type(e).__name__] += 1

    t0 = time.monotonic()
    n = 0
    while time.monotonic() - t0 < duration:
        task = asyncio.create_task(one(_text(rng, 40)))
        pending.add(task)
        task.add_done_callback(pending.discard)
        n += 1
        await asyncio.sleep(max(0.0, t0 + n * period - time.monotonic()))
    if pending:
        await asyncio.wait(pending, timeout=30)
    return {"role": "query", "sent": n, "answered": len(lat), "errors": dict(errors),
            "p50_ms": round(1000 * (pct(lat, 50) or 0), 1), "p95_ms": round(1000 * (pct(lat, 95) or 0), 1)}


async def child_stub(sc: Scenario, k: int, server: str, duration: float, sync_dir: Path, args: argparse.Namespace) -> dict[str, Any]:
    """A process that imports nothing from the application: ``--stub-requests`` HTTP requests of ten inputs, ``--stub-concurrency`` at once.

    It exists so the multi-process driver and the provider's receipt counting can be tested without the embedding stack.
    """
    import aiohttp

    (sync_dir / f"ready.{k}").write_text("ok")
    await asyncio.to_thread(_wait_for, sync_dir / "go", READY_TIMEOUT_S)
    sent = ok = limited = 0
    sem = asyncio.Semaphore(args.stub_concurrency)
    async with aiohttp.ClientSession() as session:
        async def one() -> None:
            nonlocal sent, ok, limited
            async with sem:
                sent += 1
                async with session.post(f"{server}/v1/embeddings", json={"model": "stub", "input": ["x" * 40] * 10}) as r:
                    await r.read()
                    if r.status == 429:
                        limited += 1
                    elif r.status == 200:
                        ok += 1
        await asyncio.gather(*[one() for _ in range(args.stub_requests)])
    return {"role": "stub", "index": k, "sent": sent, "ok": ok, "limited": limited, "completed": 0, "failed": 0}


def scenario_arg(sc: Scenario) -> str:
    """A scenario as one command-line value, so a child runs the scenario the parent was given, not the registry's entry."""
    return json.dumps(asdict(sc), sort_keys=True)


def scenario_from_arg(text: str) -> Scenario:
    raw = json.loads(text)
    for name in ("latency", "records"):
        raw[name] = tuple(raw[name])
    return Scenario(**raw)


def child_main(args: argparse.Namespace) -> None:
    sc = scenario_from_arg(args.scenario_json) if getattr(args, "scenario_json", "") else all_scenarios()[args.scenario]
    sync_dir = Path(args.sync_dir)
    if args.role == "index":
        res = asyncio.run(child_index(sc, args.index, args.server, args.duration, sync_dir, args.seed))
    elif args.role == "query":
        res = asyncio.run(child_query(sc, args.server, args.duration, sync_dir, args.seed))
    else:
        res = asyncio.run(child_stub(sc, args.index, args.server, args.duration, sync_dir, args))
    print("RESULT " + json.dumps(res, default=str), flush=True)


# --------------------------------------------------------------------------------------------------------------------
# Parent
# --------------------------------------------------------------------------------------------------------------------

def _spawn(cmd: list[str], log: Path) -> subprocess.Popen:
    env = {**os.environ, "GRPC_VERBOSITY": "ERROR", "PYTHONUNBUFFERED": "1"}
    return subprocess.Popen(cmd, cwd=PYTHON_ROOT, env=env, stdout=subprocess.PIPE, stderr=log.open("wb"), text=True)


def run_scenario(
    case_id: str, sc: Scenario, duration: float = 90.0, *, seed: int = 1, worker: str = "vectorstore",
    stub_requests: int = 0, stub_concurrency: int = 1, work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one scenario to the end and return its result row (``timeline`` is the provider's, second -> columns)."""
    b = gates.budgets()
    work = Path(work_dir or tempfile.mkdtemp(prefix="embed-perf-"))
    work.mkdir(parents=True, exist_ok=True)
    # Each run has its own bucket in the shared store: a case never starts on the previous case's spacing.
    os.environ["EMBED_PERF_REDIS_NS"] = f"perf-{case_id}-{seed}-{uuid.uuid4().hex[:8]}"
    sync = work / f"sync-{case_id}-{seed}"
    sync.mkdir(parents=True, exist_ok=True)
    port = free_port()
    server = f"http://127.0.0.1:{port}"
    provider = _spawn([sys.executable, "-m", "tests.perf.indexing_throughput.fake_provider", "--port", str(port)], work / "provider.log")
    children: list[tuple[str, subprocess.Popen]] = []
    try:
        for _ in range(100):
            try:
                http_json(f"{server}/stats", timeout=2)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("the fake provider did not start")
        http_json(f"{server}/config", {"rpm": 1e9, "tpm": 1e12, "base_ms": 1, "per_token_ms": 0})
        base = [sys.executable, "-m", "tests.perf.indexing_throughput.driver", "--child", "--scenario", case_id, "--server", server,
                "--duration", str(duration), "--sync-dir", str(sync), "--seed", str(seed), "--stub-requests", str(stub_requests),
                "--stub-concurrency", str(stub_concurrency),
                "--scenario-json", scenario_arg(sc)]
        roles = [("index", k) for k in range(sc.processes)] if worker == "vectorstore" else [("stub", k) for k in range(sc.processes)]
        if sc.query_rpm_frac and worker == "vectorstore":
            roles.append(("query", sc.processes))
        for role, k in roles:
            children.append((f"{role}.{k}" if role != "query" else "query",
                             _spawn([*base, "--role", role, "--index", str(k)], work / f"child-{role}-{k}.log")))
        want = [f"ready.{name.split('.')[1]}" if name != "query" else "ready.query" for name, _ in children]
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not all((sync / w).exists() for w in want):
            for name, p in children:
                if p.poll() is not None and not (sync / want[[n for n, _ in children].index(name)]).exists():
                    log = (work / f"child-{name.replace('.', '-')}.log")
                    raise RuntimeError(f"process {name} exited {p.returncode} before it was ready: {_tail(log)}")
            if time.monotonic() > deadline:
                raise TimeoutError("processes not ready")
            time.sleep(0.1)
        burst = b["burst_s"]
        if sc.unlimited_provider:
            http_json(f"{server}/config", {"rpm": 1e9, "tpm": 1e12, "mode": sc.mode, "base_ms": sc.base_ms,
                                           "per_token_ms": sc.per_token_ms, "burst_s": burst})
        else:
            http_json(f"{server}/config", {"rpm": sc.rpm, "tpm": sc.tpm, "mode": sc.mode, "base_ms": sc.base_ms,
                                           "per_token_ms": sc.per_token_ms, "burst_s": burst})
        t_go = time.monotonic()
        (sync / "go").write_text("go")
        results: list[dict[str, Any]] = []
        for name, p in children:
            out, _ = p.communicate(timeout=duration + (sc.fixed_records * 600 if sc.fixed_records else 0) + 180)
            line = next((ln for ln in reversed(out.splitlines()) if ln.startswith("RESULT ")), None)
            if p.returncode != 0 or line is None:
                raise RuntimeError(f"process {name} exited {p.returncode}: {_tail(work / ('child-' + name.replace('.', '-') + '.log'))}")
            results.append(json.loads(line[len("RESULT "):]))
        wall = time.monotonic() - t_go
        stats = http_json(f"{server}/stats")
    finally:
        for _, p in children:
            if p.poll() is None:
                p.terminate()
        provider.terminate()
        try:
            provider.wait(10)
        except subprocess.TimeoutExpired:
            provider.kill()
    idx = [r for r in results if r["role"] in ("index", "stub")]
    query = next((r for r in results if r["role"] == "query"), None)
    elapsed = duration if not sc.fixed_records else max(1, int(stats["elapsed_s"]))
    row: dict[str, Any] = {
        "case": case_id, "seed": seed, "worker": worker, "processes": sc.processes, "records_per_process": list(sc.records),
        "rpm": sc.rpm, "tpm": sc.tpm, "latency_ms": [sc.base_ms, sc.per_token_ms], "mode": sc.mode, "burst_s": burst,
        "duration_s": elapsed, "wall_s": round(wall, 1), "host_loadavg": [round(x, 2) for x in os.getloadavg()],
        "records_completed": sum(r["completed"] for r in idx), "records_failed": sum(r["failed"] for r in idx),
        "records_cut_at_end": sum(r.get("cut_at_end", 0) for r in idx),
        "failure_reasons": dict(sum((collections.Counter(r.get("failure_reasons", {})) for r in idx), collections.Counter())),
        "record_s": [s for r in idx for s in r.get("record_s", [])],
        "deliveries_max_per_record": max((r.get("deliveries", {}).get("max_per_record", 0) for r in idx), default=0),
        "facts": next((r["facts"] for r in idx if "facts" in r), {}),
        "processes_detail": idx,
        "offered_requests": stats["offered_requests"], "accepted_requests": stats["accepted_requests"], "limited": stats["limited"],
        "window_max": stats["window_max"], "batch_sizes": stats["batch_sizes"], "peak_in_flight": stats["peak_in_flight"],
        "timeline": stats["timeline"], "server_settings": stats["settings"],
        "query_limited": stats["totals"]["query_limited_requests"], "query_offered": stats["totals"]["query_offered_requests"],
        "query_p95_ms": query["p95_ms"] if query else None, "query_errors": query["errors"] if query else None,
        "query_sent": query["sent"] if query else None, "limiter_store_calls": 0,
    }
    return row


def _tail(path: Path, n: int = 2500) -> str:
    try:
        return path.read_text(errors="replace")[-n:]
    except OSError:
        return "(no log)"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--duration", type=float, default=90.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="")
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--role", default="index")
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--server", default="")
    ap.add_argument("--sync-dir", default="")
    ap.add_argument("--stub-requests", type=int, default=0)
    ap.add_argument("--stub-concurrency", type=int, default=1)
    ap.add_argument("--scenario-json", default="")
    args = ap.parse_args()
    if args.child:
        child_main(args)
        return
    row = run_scenario(args.scenario, all_scenarios()[args.scenario], args.duration, seed=args.seed)
    verdict = gates.evaluate_t1(row) if args.scenario in SCENARIOS else None
    slim = {k: v for k, v in row.items() if k not in ("timeline", "processes_detail")}
    line = json.dumps({**slim, "t1": verdict}, sort_keys=True, default=str)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with Path(args.out).open("a") as fh:
            fh.write(line + "\n")
    print(line)


if __name__ == "__main__":
    main()
