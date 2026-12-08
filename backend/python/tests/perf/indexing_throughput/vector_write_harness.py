"""Helpers for the vector-write measurements against a real Qdrant: a deterministic synthetic corpus, the production collection and
write path, and container CPU readings.

The write path is production's: ``QdrantService`` wrapped as ``VectorDBProviderFactory`` wraps it, the collection is created with
``new_collection_config`` plus the managed payload indexes, and points are built with ``vector_point_payload`` and
``deterministic_point_id``. Only the embedding call is absent. Dense vectors are clustered (256 centroids plus noise, unit length),
not real embeddings; sparse vectors have 18-42 non-zeros drawn from a Zipf-like vocabulary; a record is blocks of 6 sentence points
and 1 block point (1-2 KB of text).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.storage_layout import new_collection_config
from app.services.vector_db.traffic import VectorLane, govern_vector_traffic
from app.telemetry.modules.db_metrics import instrument_store

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

ORG = "org-bench"
POINTS_PER_BLOCK = 7
_WORDS = (
    "the of and to in is for on that with as by this are from be at or an it which not have has its their was "
    "data system model index vector record report page section table figure result process value method policy "
    "service revenue quarter growth contract term clause party agreement payment invoice schedule "
    "risk control audit compliance review request response network storage compute cluster node shard segment "
    "embedding retrieval search query document block sentence summary context source owner manager team project"
).split()


@dataclass(frozen=True)
class Corpus:
    dim: int = 1536
    seed: int = 7
    centroids: int = 256

    def __post_init__(self) -> None:
        rng = np.random.default_rng(self.seed)
        c = rng.standard_normal((self.centroids, self.dim)).astype(np.float32)
        object.__setattr__(
            self, "_centroids", c / np.linalg.norm(c, axis=1, keepdims=True)
        )
        ranks = np.arange(1, 50_001, dtype=np.float64)
        p = 1.0 / ranks
        object.__setattr__(self, "_vocab_cdf", np.cumsum(p / p.sum()))
        object.__setattr__(
            self,
            "_vocab_ids",
            (np.arange(50_000, dtype=np.int64) * 2_654_435_761) % (2**31 - 1),
        )

    def dense(self, start: int, n: int) -> np.ndarray:
        """Unit vectors for points ``start .. start+n``; the same index always gives the same vector."""
        rng = np.random.default_rng((self.seed, start, n))
        which = rng.integers(0, self.centroids, size=n)
        v = (
            self._centroids[which]
            + 0.35
            * rng.standard_normal((n, self.dim)).astype(np.float32)
            / np.sqrt(self.dim)
            * 8
        )
        return (v / np.linalg.norm(v, axis=1, keepdims=True)).astype(np.float32)

    def sparse(self, rng: np.random.Generator) -> tuple[list[int], list[float]]:
        k = int(rng.integers(18, 42))
        idx = np.unique(
            self._vocab_ids[
                np.minimum(np.searchsorted(self._vocab_cdf, rng.random(k)), 49_999)
            ]
        )
        vals = rng.uniform(0.2, 2.5, size=idx.size)
        return idx.tolist(), np.round(vals, 4).tolist()

    @staticmethod
    def text(rng: np.random.Generator, chars: int) -> str:
        out: list[str] = []
        n = 0
        while n < chars:
            w = _WORDS[int(rng.integers(0, len(_WORDS)))]
            out.append(w)
            n += len(w) + 1
        return " ".join(out).capitalize() + "."


@dataclass
class Spec:
    """One synthetic record (a virtual record id with its blocks)."""

    org_id: str
    vrid: str
    n_points: int
    first_index: int = 0
    connector_ids: tuple[str, ...] = ("conn-1",)
    record_group_ids: tuple[str, ...] = ("rg-1", "rg-2")
    root_ids: tuple[str, ...] = ("rg-1",)


@dataclass
class Prepared:
    """A record's points minus their dense vectors (kept as one float32 array until a batch is sent)."""

    spec: Spec
    ids: list[str]
    sparse: list
    payloads: list[dict]
    dense: np.ndarray

    def batches(self, size: int) -> Iterator[list]:
        from app.services.vector_db.models import VectorPoint

        for s in range(0, len(self.ids), size):
            e = min(s + size, len(self.ids))
            yield [
                VectorPoint(
                    id=self.ids[i],
                    dense_vector=self.dense[i].tolist(),
                    sparse_vector=self.sparse[i],
                    payload=self.payloads[i],
                )
                for i in range(s, e)
            ]


def prepare(corpus: Corpus, spec: Spec) -> Prepared:
    """Build the record's ids, payloads and sparse vectors with the production helpers."""
    from app.modules.transformers.vectorstore import deterministic_point_id
    from app.services.vector_db.membership import (
        reset_membership_context,
        set_membership_context,
        vector_point_payload,
    )
    from app.services.vector_db.models import SparseVector

    tokens = set_membership_context(
        spec.connector_ids, spec.record_group_ids, spec.root_ids
    )
    try:
        rev = hashlib.sha1(spec.vrid.encode()).hexdigest()[:12]
        rng = np.random.default_rng((corpus.seed, 1, spec.first_index))
        ids: list[str] = []
        sparse: list = []
        payloads: list[dict] = []
        for i in range(spec.n_points):
            block = i // POINTS_PER_BLOCK
            is_block = i % POINTS_PER_BLOCK == POINTS_PER_BLOCK - 1
            body = corpus.text(
                rng,
                int(rng.integers(1000, 2048))
                if is_block
                else int(rng.lognormal(3.6, 0.5)),
            )
            meta = {
                "virtualRecordId": spec.vrid,
                "blockId": f"{spec.vrid}-b{block}",
                "blockIndex": block,
                "orgId": spec.org_id,
                "isBlockGroup": False,
                "blockType": "text",
                "isBlock": is_block,
                "contentRev": rev,
                "embedKey": "bench0000000000k",
            }
            idx, vals = corpus.sparse(rng)
            ids.append(deterministic_point_id(meta, f"{body}#{i}"))
            sparse.append(SparseVector(indices=idx, values=vals))
            payloads.append(vector_point_payload(meta, body))
    finally:
        reset_membership_context(tokens)
    return Prepared(
        spec, ids, sparse, payloads, corpus.dense(spec.first_index, spec.n_points)
    )


# ---- a real Qdrant, driven as production drives it --------------------------------------------------------------------------


class QdrantBench:
    def __init__(self, host: str, port: int, grpc_port: int, dim: int = 1536) -> None:
        self.host, self.port, self.grpc_port, self.dim = host, port, grpc_port, dim
        self.rest = f"http://{host}:{port}"

    async def connect(self) -> IVectorDBService:
        svc = QdrantService(
            QdrantConfig(host=self.host, port=self.port, grpc_port=self.grpc_port)
        )
        await svc.connect()
        return govern_vector_traffic(
            instrument_store(svc, "vector"), VectorLane.INDEXING
        )

    async def create(self, svc: IVectorDBService, name: str) -> None:
        """What a new collection gets in production: the registry's config, then the managed payload indexes."""
        if await svc.collection_exists(name):
            await svc.delete_collection(name)
        config = new_collection_config(
            self.dim, enable_sparse=svc.get_capabilities().supports_sparse_vectors
        )
        await svc.create_collection(collection_name=name, config=config)
        memory = config.tiers.payload_indexes
        for field_name, schema in PAYLOAD_KEYWORD_INDEXES:
            await svc.create_index(
                collection_name=name,
                field_name=field_name,
                field_schema={**schema, "memory": memory.value}
                if memory is not None
                else schema,
            )

    def collection_info(self, name: str) -> dict:
        with urllib.request.urlopen(f"{self.rest}/collections/{name}", timeout=30) as r:
            return json.loads(r.read())["result"]

    async def ingest(
        self,
        svc: IVectorDBService,
        name: str,
        rec: Prepared,
        batch: int = 50,
        per_record_concurrency: int = 5,
    ) -> None:
        """One record's batches, each record with its own semaphore, as the indexing path sends them."""
        import asyncio

        sem = asyncio.Semaphore(per_record_concurrency)

        async def one(points: list) -> None:
            async with sem:
                await svc.upsert_points(collection_name=name, points=points)

        await asyncio.gather(*[one(b) for b in rec.batches(batch)])


# ---- container CPU (Docker Engine API over the unix socket; one-shot reads) ---------------------------------------------------


def _docker_socket() -> str:
    env = os.environ.get("DOCKER_HOST", "")
    if env.startswith("unix://"):
        return env[len("unix://") :]
    try:
        host = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            text=True,
        ).strip()
        if host.startswith("unix://"):
            return host[len("unix://") :]
    except Exception:
        pass
    return "/var/run/docker.sock"


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(self._path)


def container_cpu_s(name: str) -> float:
    """Total CPU seconds the container has used (``cpu_usage.total_usage``), exact deltas."""
    conn = _UnixHTTPConnection(_docker_socket())
    try:
        conn.request("GET", f"/containers/{name}/stats?stream=false&one-shot=true")
        data = json.loads(conn.getresponse().read())
    finally:
        conn.close()
    return (
        int(
            ((data.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage")
            or 0
        )
        / 1e9
    )


def monotonic() -> float:
    return time.monotonic()
