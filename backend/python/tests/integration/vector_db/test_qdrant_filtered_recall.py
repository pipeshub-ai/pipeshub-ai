"""Recall of a record-level (virtualRecordId) filter on a real Qdrant, against brute force.

A filter admitting about a quarter of an HNSW segment, more than the segment's plain-scan cutoff (``full_scan_threshold``
10,000 KB, 5,000 points of 1024-dim float16), is searched by Qdrant's filtered HNSW walk. A record's chunks are each other's
neighbours, so the admitted points form islands the walk cannot leave: recall@50 fell to 0.76 mean, 0.14 min, on a 40k-point
benchmark. ACORN on the dense leg crosses them. This test uses that benchmark's corpus (bag-of-words embeddings of topical
records, light / medium / heavy chunk counts) at an eighth of its size, laid out as one segment of the benchmark's size.

Run: QDRANT_HOST=localhost pytest tests/integration/vector_db/test_qdrant_filtered_recall.py -m integration --timeout=900
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    VectorPoint,
)
from tests.integration.vector_db.conftest import make_collection

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

SEED = 20261219
DIM = 1024
ORG = "5f" * 12
WORDS_PER_CHUNK = 40
VOCAB = 8000
TOPICS = 50
TOPIC_WORDS = 30
TOPIC_SHARE = 0.4
LIGHT, MEDIUM, HEAVY = 4_000, 500, 25
ADMITTED_POINTS = 6_000  # a quarter of the segment, over its 5,000-point plain-scan cutoff
QUERIES = 30
LIMIT = 50
# Qdrant scores float16 vectors with up to 1.4e-4 absolute error: a miss closer than this to the k-th score is a tie.
SCORE_EPS = 3e-4
UPSERT_BATCH = 500


def _corpus() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(vectors, chunk record, record start, record chunk count, word vectors) of a seeded synthetic corpus."""
    rng = np.random.default_rng(SEED)
    n = np.concatenate([
        rng.geometric(0.67, LIGHT),
        rng.integers(5, 31, MEDIUM),
        rng.integers(100, 401, HEAVY),
    ]).astype(np.int64)
    n = n[rng.permutation(len(n))]
    topics = rng.integers(0, TOPICS, len(n))
    start = np.concatenate([[0], np.cumsum(n)[:-1]])
    total = int(n.sum())
    chunk_rec = np.repeat(np.arange(len(n)), n)
    zipf = 1.0 / np.arange(1, VOCAB + 1) ** 1.05
    zipf /= zipf.sum()
    topical = rng.random((total, WORDS_PER_CHUNK)) < TOPIC_SHARE
    general = rng.choice(VOCAB, size=(total, WORDS_PER_CHUNK), p=zipf)
    topic_word = VOCAB + topics[chunk_rec][:, None] * TOPIC_WORDS + rng.integers(0, TOPIC_WORDS, (total, WORDS_PER_CHUNK))
    tokens = np.where(topical, topic_word, general)
    word_vecs = (np.random.default_rng(SEED + 1).standard_normal((VOCAB + TOPICS * TOPIC_WORDS, DIM)) / math.sqrt(DIM)).astype(
        np.float32
    )
    return _embed(tokens, word_vecs), chunk_rec, start, n, word_vecs


def _embed(tokens: np.ndarray, word_vecs: np.ndarray) -> np.ndarray:
    v = word_vecs[tokens].sum(axis=1)
    return (v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-12)).astype(np.float32)


def _point_id(c: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"st0/{SEED}/{c}"))


def _vrid(r: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"st0-vrid/{SEED}/{r}"))


async def _one_indexed_segment(svc, name: str, points: int) -> None:
    """Merge the collection into one segment and wait until its HNSW graph covers every point.

    Production spreads a collection over up to eight segments; a bench-sized segment (20k-28k points) is what puts a quarter
    of it over the plain-scan cutoff, and one is enough here. Qdrant keeps an empty appendable segment beside the indexed one.
    """
    from qdrant_client.http.models import OptimizersConfigDiff

    await svc.client.update_collection(collection_name=name, optimizers_config=OptimizersConfigDiff(default_segment_number=1))
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        info = await svc.client.get_collection(name)
        if (
            info.status.value == "green"
            and info.segments_count <= 2
            and (info.indexed_vectors_count or 0) >= points
        ):
            return
        await asyncio.sleep(2)
    pytest.fail(f"the collection did not settle into one indexed segment: {info.segments_count} segments, "
                f"{info.indexed_vectors_count}/{points} indexed, status {info.status}")


@pytest.fixture(scope="module")
async def recall_world(qdrant_service) -> AsyncIterator[tuple]:
    vecs, chunk_rec, start, n, word_vecs = _corpus()
    name = make_collection("acorn")
    await qdrant_service.create_collection(name, CollectionConfig(embedding_size=DIM, enable_sparse=False))
    try:
        for field, schema in PAYLOAD_KEYWORD_INDEXES:
            await qdrant_service.create_index(name, field, schema)
        for s in range(0, len(vecs), UPSERT_BATCH):
            await qdrant_service.upsert_points(name, [
                VectorPoint(id=_point_id(i), dense_vector=vecs[i].tolist(),
                            payload={"metadata": {"orgId": ORG, "virtualRecordId": _vrid(int(chunk_rec[i]))}})
                for i in range(s, min(s + UPSERT_BATCH, len(vecs)))
            ])
        await _one_indexed_segment(qdrant_service, name, len(vecs))

        rng = np.random.default_rng(SEED + 7)
        order = rng.permutation(len(n))
        records = np.sort(order[: int(np.searchsorted(np.cumsum(n[order]), ADMITTED_POINTS)) + 1])
        chunks = np.concatenate([np.arange(start[r], start[r] + n[r]) for r in records])
        qrng = np.random.default_rng(SEED + 31)
        queries = []
        for _ in range(QUERIES):
            t = int(qrng.integers(0, TOPICS))
            words = [VOCAB + t * TOPIC_WORDS + int(i) for i in qrng.choice(TOPIC_WORDS, 3, replace=False)] + [
                int(qrng.integers(50, 2000))
            ]
            queries.append(_embed(np.asarray([words]), word_vecs)[0])
        yield qdrant_service, name, vecs, chunks, [_vrid(int(r)) for r in records], queries
    finally:
        await qdrant_service.delete_collection(name)


def _recall(found: list[str], vecs: np.ndarray, chunks: np.ndarray, q: np.ndarray) -> float:
    """Share of the top ``LIMIT`` that ``found`` holds, a point tied with the k-th within ``SCORE_EPS`` counting as found."""
    half = vecs[chunks].astype(np.float16).astype(np.float32)
    qh = q.astype(np.float16).astype(np.float32)
    scores = (half @ qh) / (np.linalg.norm(half, axis=1) * np.linalg.norm(qh) + 1e-12)
    kth = float(np.sort(scores)[-LIMIT])
    by_id = {_point_id(int(c)): float(s) for c, s in zip(chunks, scores)}
    assert all(f in by_id for f in found), "a point outside the filter was returned"
    return min(LIMIT, sum(1 for f in found if by_id[f] >= kth - SCORE_EPS)) / LIMIT


async def test_a_record_filter_over_a_quarter_of_a_segment_finds_the_true_nearest(recall_world) -> None:
    svc, name, vecs, chunks, vrids, queries = recall_world
    assert len(chunks) > 5_000, "the admitted set must be over the plain-scan cutoff for the graph walk to be used"
    flt = FilterExpression(must=[
        FieldCondition(key="metadata.orgId", value=ORG),
        FieldCondition(key="metadata.virtualRecordId", values=vrids),
    ])
    recalls = []
    for q in queries:
        (hits,) = await svc.query_nearest_points(
            name, [HybridSearchRequest(dense_query=q.tolist(), filter=flt, limit=LIMIT, with_payload=False)]
        )
        recalls.append(_recall([h.id for h in hits], vecs, chunks, q))
    mean, low = float(np.mean(recalls)), float(np.min(recalls))
    # Measured here: filtered HNSW 0.79 mean, 0.02 min; ACORN 0.98-0.99 mean, 0.90-0.92 min (the graph is built by several
    # threads, so it varies a little between runs); an exact scan 1.00.
    assert mean >= 0.95 and low >= 0.8, f"recall@{LIMIT} mean {mean:.3f}, min {low:.2f} over {len(recalls)} queries"
