"""Does a collection hold vectors of this embedder? Embed a random sample of its stored chunks again and compare.

A manifest label can be lost or stale; the stored vectors cannot. A chunk's dense vector is the embedding of its
``page_content`` (the indexing path embeds exactly that text), so the model that built the index gives back nearly the
same vector (cosine within 0.002 of 1, measured on a bge-m3 index, int8 weights against fp32 included), and another
model gives back an unrelated one (cosine about 0 +- 0.07, bge-large-en-v1.5 on the same index, same dimension).

The thresholds keep wide margins on both sides: precision, revision or window differences between build and probe
cost about 0.001, and a collection half rebuilt under another model lands in inconclusive, never in pass, once at
least 5 % of its points are of the other model. The probe tells model families apart, not checkpoints of one model.
"""

from __future__ import annotations

import math
import random
import statistics
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from app.models.blocks import BlockType
from app.services.vector_db.errors import VectorsNotFetchable

if TYPE_CHECKING:
    from langchain_core.embeddings import Embeddings

    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import VectorPoint

PASS_MEDIAN = 0.95
PASS_P5 = 0.90
FAIL_MEDIAN = 0.50
MIN_SAMPLE = 16
SAMPLE = 32
# Drawn before their texts and vectors are read: some may turn out to have no text.
_CANDIDATES = 2 * SAMPLE
_PAGE = 1000
# Stores keep half-precision originals (pgvector halfvec, Redis FLOAT16): a norm off by more than this is not a unit vector.
_NORM_TOLERANCE = 0.01
_SCAN_FIELDS = ["metadata.virtualRecordId", "metadata.blockId", "metadata.blockType"]


class Verdict(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class ProbeResult:
    verdict: Verdict
    sampled: int
    median: float | None = None
    p5: float | None = None
    # Why it is inconclusive without numbers: too_few_points, vectors_not_fetchable, vectors_not_unit_floats.
    reason: str | None = None
    dimension: int | None = None
    # The sampled points' ``metadata.embedKey`` values, supporting evidence only (older points have none).
    embed_keys: Counter = field(default_factory=Counter)


def verdict_of(cosines: list[float]) -> tuple[Verdict, float, float]:
    """Pass: median >= 0.95 and p5 >= 0.90. Fail (another model): median < 0.50. Anything between: inconclusive."""
    median = statistics.median(cosines)
    p5 = statistics.quantiles(cosines, n=20, method="inclusive")[0]
    if median >= PASS_MEDIAN and p5 >= PASS_P5:
        return Verdict.PASS, median, p5
    if median < FAIL_MEDIAN:
        return Verdict.FAIL, median, p5
    return Verdict.INCONCLUSIVE, median, p5


async def probe_collection(
    vector_db: IVectorDBService,
    collection: str,
    embedder: Embeddings,
    *,
    org_ids: list[str],
    multimodal: bool,
    rng: random.Random | None = None,
) -> ProbeResult:
    """Re-embed a random sample of ``collection``'s stored chunks with ``embedder`` and compare with their stored vectors.

    The sample is drawn uniformly over every org's points (each store scans one org at a time, and pgvector pages in
    insertion order, so the first page alone would be the oldest points). On a multimodal embedder an image point's
    vector came from the image, not its text, so image points are left out. A store failure raises: an outage is never
    a verdict. ``sampled`` 0 means the collection holds no points to judge.
    """
    rng = rng or random.Random()
    candidates = await _draw(vector_db, collection, org_ids, multimodal=multimodal, rng=rng)
    points: list[VectorPoint] = []
    try:
        for org, picked in candidates:
            if len(points) >= SAMPLE:
                break
            point = await _whole(vector_db, collection, org, picked)
            if point is not None and str(point.payload.get("page_content") or "").strip():
                points.append(point)
    except VectorsNotFetchable:
        return ProbeResult(Verdict.INCONCLUSIVE, 0, reason="vectors_not_fetchable")
    keys = Counter(str((p.payload.get("metadata") or {}).get("embedKey") or "") for p in points)
    keys.pop("", None)
    if len(points) < MIN_SAMPLE:
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="too_few_points", embed_keys=keys)
    if not all(_unit_floats(p.dense_vector) for p in points):
        # A store that hands back quantised or unnormalised vectors would lower the true model's cosine: not a measure.
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="vectors_not_unit_floats", embed_keys=keys)
    fresh = await embedder.aembed_documents([str(p.payload["page_content"]) for p in points])
    dimension = len(fresh[0]) if fresh else None
    if any(len(new) != len(p.dense_vector) for new, p in zip(fresh, points)):
        return ProbeResult(Verdict.FAIL, len(points), reason="dimension_differs", dimension=dimension, embed_keys=keys)
    verdict, median, p5 = verdict_of([_cosine(new, p.dense_vector) for new, p in zip(fresh, points)])
    return ProbeResult(verdict, len(points), round(median, 4), round(p5, 4), dimension=dimension, embed_keys=keys)


async def _draw(
    vector_db: IVectorDBService, collection: str, org_ids: list[str], *, multimodal: bool, rng: random.Random,
) -> list[tuple[str, VectorPoint]]:
    """A uniform random draw (reservoir sampling) over every org's points, reading only the fields that find a point again."""
    reservoir: list[tuple[str, VectorPoint]] = []
    seen = 0
    for org in org_ids:
        scan = await vector_db.filter_collection(must={"orgId": org})
        offset = None
        while True:
            page = await vector_db.scroll(collection, scan, _PAGE, offset, with_payload=_SCAN_FIELDS)
            for point in page.points:
                meta = point.payload.get("metadata") or {}
                if not meta.get("virtualRecordId") or not meta.get("blockId"):
                    continue
                if multimodal and meta.get("blockType") == BlockType.IMAGE.value:
                    continue
                seen += 1
                if len(reservoir) < _CANDIDATES:
                    reservoir.append((org, point))
                elif (slot := rng.randrange(seen)) < _CANDIDATES:
                    reservoir[slot] = (org, point)
            if not page.next_offset or page.next_offset == offset:
                break
            offset = page.next_offset
    rng.shuffle(reservoir)
    return reservoir


async def _whole(vector_db: IVectorDBService, collection: str, org: str, picked: VectorPoint) -> VectorPoint | None:
    meta = picked.payload["metadata"]
    found = await vector_db.scroll_with_vectors(
        collection,
        await vector_db.filter_collection(
            must={"orgId": org, "virtualRecordId": meta["virtualRecordId"], "blockId": meta["blockId"]}
        ),
        _PAGE,
    )
    return next((p for p in found.points if p.id == picked.id), None)


def _unit_floats(vector: object) -> bool:
    if not isinstance(vector, list) or not vector:
        return False
    if not all(isinstance(x, float) and math.isfinite(x) for x in vector):
        return False
    return abs(math.sqrt(math.fsum(x * x for x in vector)) - 1.0) <= _NORM_TOLERANCE


def _cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(math.fsum(y * y for y in b))
    return math.fsum(x * y for x, y in zip(a, b)) / norm if norm else 0.0
