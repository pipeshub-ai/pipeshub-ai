# ruff: noqa: ANN201, ANN202, ANN001, RUF100, T201
"""Slot hold of the record path (``SinkOrchestrator.index``) on real stores. Not collected by pytest.

Drives the sink's real index step (vector store, entity index, graph writes, status write) over a real Qdrant and a real graph
store, with a fake embedding provider and a stubbed blob service, ``--concurrency`` records at a time (the light index slots).
It reports, per record, the hold (wall time of the index step) and the stage totals the ``index.end`` line carries, and counts every
graph and vector call, so a change that removes a round trip shows in the count whatever the stores' speed on this host.

  QDRANT_HOST=localhost QDRANT_PORT=26333 NEO4J_URI=bolt://localhost:27687 NEO4J_PASSWORD=ensure-it-pass \\
    python tests/perf/bench_indexing_hold.py neo4j --records 160 --concurrency 32 --blocks 30 --out /tmp/hold.json

Without ``--reindex`` it indexes new records (first index); ``--reindex`` indexes each record a second time. ``--kv-latency-ms`` adds a delay to every
read of the configuration store (a Redis read on a loaded stack; the number of reads is reported either way). ``--embed-latency-ms``
is the fake provider's answer time.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import json
import logging
import os
import statistics
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus  # noqa: E402
from app.models.blocks import Block, BlocksContainer, BlockType  # noqa: E402
from app.models.entities import Record, RecordType  # noqa: E402
from app.modules.transformers import entity_vectorstore as evs  # noqa: E402
from app.modules.transformers import vectorstore as vs  # noqa: E402
from app.modules.transformers.entity_vectorstore import EntityVectorStore  # noqa: E402
from app.modules.transformers.sink_orchestrator import SinkOrchestrator  # noqa: E402
from app.modules.transformers.transformer import TransformContext  # noqa: E402
from app.modules.transformers.vectorstore import VectorStore  # noqa: E402
from app.services.vector_db.collection_manifest import CollectionManifestStore  # noqa: E402
from app.services.vector_db.collection_registry import CollectionRegistry  # noqa: E402
from app.services.vector_db.models import CollectionConfig  # noqa: E402
from app.services.vector_db.qdrant.config import QdrantConfig  # noqa: E402
from app.services.vector_db.qdrant.qdrant import QdrantService  # noqa: E402
from app.services.vector_db.strategies.single import SingleCollectionStrategy  # noqa: E402
from app.core import org_context  # noqa: E402
from app.utils import indexing_timing  # noqa: E402

try:
    from app.modules.indexing.embed_resume import is_first_index_vrid, mark_fresh_vrid
except ImportError:  # a checkout from before the mark existed
    is_first_index_vrid = mark_fresh_vrid = None
from tests.support.embedding_config import config_service, embedding_config  # noqa: E402

RECORDS = CollectionNames.RECORDS.value
DIM = 1024
ORG = "5f0c1d2e3a4b5c6d7e8f9a0b"
logger = logging.getLogger("bench-hold")


class FakeEmbeddings:
    """The fake embedding provider: deterministic vectors, a fixed answer time, a request counter."""

    model_name = "bench-embed"

    def __init__(self, latency: float, counter: Counter) -> None:
        self.latency = latency
        self.counter = counter

    async def aembed_documents(self, texts):
        self.counter["embed_requests"] += 1
        self.counter["embed_texts"] += len(texts)
        await asyncio.sleep(self.latency)
        return [self._vec(t) for t in texts]

    def embed_documents(self, texts):
        self.counter["embed_requests"] += 1
        self.counter["embed_texts"] += len(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)

    async def aembed_query(self, text):
        self.counter["embed_requests"] += 1
        self.counter["embed_texts"] += 1
        await asyncio.sleep(self.latency)
        return self._vec(text)

    @staticmethod
    def _vec(text: str) -> list[float]:
        h = abs(hash(text))
        return [((h >> (i % 20)) % 97 + 1) / 97.0 for i in range(DIM)]


def count_calls(obj, counter: Counter, prefix: str) -> None:
    """Wrap every public coroutine method of ``obj`` so each call is counted under ``prefix.name``."""
    for name, _ in inspect.getmembers(type(obj), inspect.iscoroutinefunction):
        if name.startswith("_"):
            continue
        bound = getattr(obj, name)

        def wrap(bound=bound, name=name):
            async def counted(*a, **kw):
                counter[f"{prefix}.{name}"] += 1
                return await bound(*a, **kw)

            return counted

        setattr(obj, name, wrap())


async def connect_graph(kind: str):
    if kind == "neo4j":
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        os.environ.setdefault("NEO4J_USERNAME", "neo4j")
        os.environ["NEO4J_URI"] = os.environ.get("NEO4J_URI", "bolt://localhost:27687")
        os.environ["NEO4J_PASSWORD"] = os.environ.get("NEO4J_PASSWORD", "ensure-it-pass")
        os.environ["NEO4J_DATABASE"] = "neo4j"
        provider = Neo4jProvider(logger, MagicMock())
    elif kind == "arango":
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value={
            "url": os.environ.get("ARANGO_URL", "http://localhost:28529"), "username": "root",
            "password": os.environ.get("ARANGO_PASSWORD", "ensure-it-pass"), "db": "ix1_bench",
        })
        provider = ArangoHTTPProvider(logger, cfg)
    else:
        raise SystemExit(f"unknown graph store {kind}")
    if not await provider.connect():
        raise SystemExit(f"cannot connect to {kind}")
    await provider.ensure_schema()
    return provider


def make_record(run: str, n: int, blocks: int, group: str) -> Record:
    text = " ".join(f"word{i}" for i in range(60))
    return Record(
        id=f"{run}-r{n}", org_id=ORG, virtual_record_id=str(uuid.uuid4()), record_name=f"file{n}.txt", record_type=RecordType.FILE,
        external_record_id=f"ext-{run}-{n}", version=1, origin="CONNECTOR", connector_name=Connectors.KNOWLEDGE_BASE,
        connector_id=f"conn-{run}", record_group_id=group,
        block_containers=BlocksContainer(
            blocks=[Block(index=i, type=BlockType.TEXT, data=f"{text} block {i} of {n}") for i in range(blocks)],
            block_groups=[],
        ),
    )


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("graph", choices=["neo4j", "arango"])
    ap.add_argument("--records", type=int, default=96)
    ap.add_argument("--concurrency", type=int, default=32)
    ap.add_argument("--blocks", type=int, default=30)
    ap.add_argument("--reindex", action="store_true", help="index each record a second time and report that pass")
    ap.add_argument("--kv-latency-ms", type=float, default=0.0)
    ap.add_argument("--embed-latency-ms", type=float, default=50.0)
    ap.add_argument("--expire-existence-every", type=float, default=0.0, help="seconds; expire the collection check on this period")
    ap.add_argument("--out")
    args = ap.parse_args()
    if args.concurrency < 1:
        ap.error("--concurrency must be at least 1")
    if args.records < (1 if args.reindex else 2):
        ap.error("--records must be at least 2 (the first record warms the process up), or 1 with --reindex")

    run = uuid.uuid4().hex[:8]
    counter: Counter = Counter()
    cfg = config_service(embedding_config("openAI", "bench-embed", apiKey="k"))
    kv_reads = {"n": 0}
    real_get = cfg.store.get_key

    async def get_key(key, *a, **kw):
        kv_reads["n"] += 1
        if args.kv_latency_ms:
            await asyncio.sleep(args.kv_latency_ms / 1000)
        return await real_get(key, *a, **kw)

    cfg.store.get_key = get_key

    qdrant = QdrantService(QdrantConfig.from_dict({
        "host": os.environ.get("QDRANT_HOST", "localhost"), "port": int(os.environ.get("QDRANT_PORT", "26333")),
        "prefer_grpc": False,
    }))
    await qdrant.connect()
    graph = await connect_graph(args.graph)
    caps = qdrant.get_capabilities()
    collection = f"records_{run}"
    registry = CollectionRegistry(
        vector_db_service=qdrant,
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size, enable_sparse=caps.supports_sparse_vectors),
        manifest_store=CollectionManifestStore(cfg, logger),
        logger=logger,
    )
    registry.resolve_write_collection = lambda ctx, _n=collection: _n  # one collection per run, so runs do not share points
    embeddings = FakeEmbeddings(args.embed_latency_ms / 1000, counter)
    gateway = MagicMock()
    gateway.probe_dimension = AsyncMock(return_value=DIM)
    entity_store = EntityVectorStore(logger, cfg, qdrant, collection_name=f"entities_{run}")
    entity_store._dense_embeddings = embeddings
    vector_store = VectorStore(logger=logger, config_service=cfg, graph_provider=graph, collection_registry=registry, vector_db_service=qdrant)
    sink = SinkOrchestrator(
        graphdb=AsyncMock(), blob_storage=AsyncMock(), vector_store=vector_store, graph_provider=graph, logger=logger,
        config_service=cfg, entity_vector_store=entity_store,
    )
    # The blob service is Node's, not this change's: its steps are stubbed.
    sink.write_blob = AsyncMock()
    sink._write_artifacts = AsyncMock(return_value=None)
    sink._save_reconciliation_metadata = AsyncMock()
    sink._describe_images = AsyncMock()
    count_calls(graph, counter, "graph")
    count_calls(qdrant, counter, "vector")

    async def build(_cs, cfg_entry, sdk_retries=None):
        return embeddings

    patches = [
        patch.object(vs, "build_embeddings", build), patch.object(evs, "build_embeddings", build),
        patch.object(vs, "get_embedding_gateway", return_value=gateway),
        patch.object(vs, "_model_window", AsyncMock(return_value=None)),
    ]
    for p in patches:
        p.start()

    group = f"grp-{run}"
    await graph.batch_upsert_nodes(
        [{"id": group, "orgId": ORG, "groupName": "Bench group", "groupType": "KB", "connectorName": "KB",
          "connectorId": f"conn-{run}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
        CollectionNames.RECORD_GROUPS.value,
    )
    records = [make_record(run, n, args.blocks, group) for n in range(args.records)]
    for r in records:
        node = {**r.to_arango_base_record(), "indexingStatus": ProgressStatus.IN_PROGRESS.value}
        assert await graph.batch_upsert_nodes([node], RECORDS)

    holds: list[float] = []
    stage_sums: dict[str, list[float]] = {}
    stage_counts: dict[str, list[int]] = {}
    sem = asyncio.Semaphore(args.concurrency)

    async def one(rec: Record) -> None:
        async with sem:
            ctx = TransformContext(record=rec.model_copy(deep=True), settings={})
            indexing_timing.begin_record(rec.id, "bench", "light")
            if not args.reindex and is_first_index_vrid is not None:
                # The handler's own decision (events.py calls this predicate with these inputs for a new record), not a hand-set mark.
                if is_first_index_vrid(
                    minted_here=True, stored_vrid=None, marker={}, resumed=False, store_only=False, rebuild_shared=False,
                    twin_vrid=None, swap_old_vrid=None, prev_vrid=None, abandoned_vrid=None,
                ):
                    mark_fresh_vrid(rec.virtual_record_id)
            started = time.perf_counter()
            try:
                with org_context.for_org(ORG, job="bench"):
                    await sink.index(ctx)
            finally:
                holds.append(time.perf_counter() - started)
                tl = indexing_timing.current_timeline()
                for name, (count, total, _max) in (tl.stage_totals() if tl else {}).items():
                    stage_sums.setdefault(name, []).append(total)
                    stage_counts.setdefault(name, []).append(count)

    async def expirer() -> None:
        while args.expire_existence_every:
            await asyncio.sleep(args.expire_existence_every)
            for name, entry in list(registry._existence._entries.items()):
                registry._existence._entries[name] = type(entry)(checked_at=entry.checked_at - 3600, dimension=entry.dimension)

    task: asyncio.Future | None = None
    try:
        # Warm: the first record builds the model and the collection, as the first record of a process does.
        await one(records[0])
        if args.reindex:
            await asyncio.gather(*[one(r) for r in records[1:]])
            for r in records:  # a second index of each record: the record is COMPLETED now and comes back
                await graph.batch_update_nodes([{"id": r.id, "indexingStatus": ProgressStatus.IN_PROGRESS.value}], RECORDS)
        holds.clear(); stage_sums.clear(); stage_counts.clear(); counter.clear(); kv_reads["n"] = 0
        task = asyncio.ensure_future(expirer())
        wall = time.perf_counter()
        todo = records if args.reindex else records[1:]
        await asyncio.gather(*[one(r) for r in todo])
        wall = time.perf_counter() - wall
        task.cancel()
        n = len(todo)
        result = {
            "graph": args.graph, "mode": "reindex" if args.reindex else "first", "records": n, "concurrency": args.concurrency,
            "blocks": args.blocks, "wall_s": round(wall, 3), "files_per_s": round(n / wall, 2),
            "hold_mean_s": round(statistics.mean(holds), 3), "hold_p50_s": round(statistics.median(holds), 3),
            "hold_max_s": round(max(holds), 3),
            "stages_s_per_file": {k: round(sum(v) / n, 3) for k, v in sorted(stage_sums.items(), key=lambda kv: -sum(kv[1]))},
            "stage_calls_per_file": {k: round(sum(v) / n, 2) for k, v in stage_counts.items()},
            "calls_per_file": {k: round(v / n, 2) for k, v in sorted(counter.items())},
            "kv_reads_per_file": round(kv_reads["n"] / n, 2),
            "graph_calls_per_file": round(sum(v for k, v in counter.items() if k.startswith("graph.")) / n, 2),
            "vector_calls_per_file": round(sum(v for k, v in counter.items() if k.startswith("vector.")) / n, 2),
        }
        print(json.dumps(result, indent=1))
        if args.out:
            Path(args.out).write_text(json.dumps(result, indent=1))
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for p in patches:
            p.stop()
        for name in (collection, f"entities_{run}"):
            with contextlib.suppress(Exception):
                await qdrant.delete_collection(name)
        await qdrant.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
