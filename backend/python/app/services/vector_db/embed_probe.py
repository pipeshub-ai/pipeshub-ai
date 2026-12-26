"""Does a collection hold vectors of this embedder? Embed a random sample of its stored chunks again and compare.

A manifest label can be lost or stale; the stored vectors cannot. A chunk's dense vector is the embedding of its
``page_content`` (the indexing path embeds exactly that text), so the model that built the index gives back nearly the
same vector (cosine within 0.002 of 1, measured on a bge-m3 index, int8 weights against fp32 included), and another
model gives back an unrelated one (cosine about 0 +- 0.07, bge-large-en-v1.5 on the same index, same dimension).

A pass needs every sampled chunk to match (no cosine below 0.50) besides median >= 0.95 and p5 >= 0.90, so one sampled
point of another model blocks it. A collection with a share ``f`` of its points from another model still passes when
none of them is drawn: with probability (1 - f) ** 128, 0.14 % at f = 5 %, 28 % at f = 1 %. Precision, revision or
window differences between build and probe cost about 0.001, far from any bar. The probe tells model families apart,
not checkpoints of one model.
"""

from __future__ import annotations

import asyncio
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
PASS_MIN = 0.50
FAIL_MEDIAN = 0.50
MIN_SAMPLE = 16
SAMPLE = 128
# Drawn before their texts and vectors are read: some may turn out to have no text.
_CANDIDATES = 2 * SAMPLE
_PAGE = 1000
_FETCH_PAGE = 1000
# Chosen points fetched whole per read, by their records and blocks.
_FETCH_BATCH = 32
# Points the scan cannot find again (no record or block id) are never sampled: past this share of the scan they could
# hide another model's points, the share the pass rule is built to catch, so the probe is inconclusive.
_UNLOCATABLE_SHARE = 0.05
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
    # Why it is inconclusive without numbers: too_few_points, vectors_not_fetchable, vectors_not_unit_floats; or
    # dimension_differs for a fail.
    reason: str | None = None
    dimension: int | None = None
    # The sampled points' ``metadata.embedKey`` values, supporting evidence only (older points have none).
    embed_keys: Counter = field(default_factory=Counter)
    # Points the scan went over (0: the collection holds none in these orgs), and whether it stopped at its bound: then
    # the sample is of the points scanned first (the oldest on pgvector, which pages in insertion order), not of all.
    scanned: int = 0
    scan_capped: bool = False
    minimum: float | None = None


def verdict_of(cosines: list[float]) -> tuple[Verdict, float, float]:
    """Pass: median >= 0.95, p5 >= 0.90 and no cosine below 0.50. Fail (another model): median < 0.50. Else inconclusive."""
    median = statistics.median(cosines)
    p5 = statistics.quantiles(cosines, n=20, method="inclusive")[0]
    if median >= PASS_MEDIAN and p5 >= PASS_P5 and min(cosines) >= PASS_MIN:
        return Verdict.PASS, median, p5
    if median < FAIL_MEDIAN:
        return Verdict.FAIL, median, p5
    return Verdict.INCONCLUSIVE, median, p5


@dataclass
class _Scan:
    seen: int = 0
    unlocatable: int = 0
    capped: bool = False


async def probe_collection(
    vector_db: IVectorDBService,
    collection: str,
    embedder: Embeddings,
    *,
    org_ids: list[str],
    multimodal: bool,
    rng: random.Random | None = None,
    max_scan: int | None = None,
    max_scan_seconds: float | None = None,
) -> ProbeResult:
    """Re-embed a random sample of ``collection``'s stored chunks with ``embedder`` and compare with their stored vectors.

    The sample is drawn uniformly over every org's points (each store scans one org at a time, and pgvector pages in
    insertion order, so the first page alone would be the oldest points). ``max_scan`` / ``max_scan_seconds`` bound
    the scan; a scan that reaches its bound ends the probe there, inconclusive with ``scan_capped`` (a part of the
    collection is no sample of it), before any point is fetched or embedded. On a multimodal embedder an image point's
    vector came from the image, not its text, so image points are left out. Points with no record or block id cannot
    be found again and are not sampled; when they are more than 5 % of the scan the probe is inconclusive. A store
    failure raises, a timeout of the store's own included: an outage is never a verdict.
    """
    rng = rng or random.Random()
    scan = _Scan()
    candidates = await _draw(vector_db, collection, org_ids, scan, multimodal=multimodal, rng=rng,
                             max_scan=max_scan, max_scan_seconds=max_scan_seconds)
    base = {"scanned": scan.seen, "scan_capped": scan.capped}
    if scan.capped:
        return ProbeResult(Verdict.INCONCLUSIVE, 0, reason="scan_capped", **base)
    if scan.seen and scan.unlocatable / scan.seen > _UNLOCATABLE_SHARE:
        return ProbeResult(Verdict.INCONCLUSIVE, 0, reason="points_without_ids", **base)
    try:
        points = await _fetch(vector_db, collection, candidates)
    except VectorsNotFetchable:
        return ProbeResult(Verdict.INCONCLUSIVE, 0, reason="vectors_not_fetchable", **base)
    keys = Counter(str((p.payload.get("metadata") or {}).get("embedKey") or "") for p in points)
    keys.pop("", None)
    if len(points) < MIN_SAMPLE:
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="too_few_points", embed_keys=keys, **base)
    if not all(_unit_floats(p.dense_vector) for p in points):
        # A store that hands back quantised or unnormalised vectors would lower the true model's cosine: not a measure.
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="vectors_not_unit_floats", embed_keys=keys, **base)
    fresh = await embedder.aembed_documents([str(p.payload["page_content"]) for p in points])
    if len(fresh) != len(points):
        # A provider can answer with fewer vectors than texts; compared pairwise, the rest would go unchecked.
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="short_embedding_response", embed_keys=keys, **base)
    dimension = len(fresh[0]) if fresh else None
    if any(len(new) != len(p.dense_vector) for new, p in zip(fresh, points)):
        return ProbeResult(Verdict.FAIL, len(points), reason="dimension_differs", dimension=dimension, embed_keys=keys, **base)
    # A NaN or infinite component is no measure: its cosine is NaN (which min() and the median pass over), or the sum
    # of opposite infinities raises. Checked on the components first, and on the cosines for an overflow.
    finite = all(math.isfinite(x) for new in fresh for x in new)
    cosines = [_cosine(new, p.dense_vector) for new, p in zip(fresh, points)] if finite else []
    if not finite or not all(math.isfinite(c) for c in cosines):
        return ProbeResult(Verdict.INCONCLUSIVE, len(points), reason="embedding_not_finite", dimension=dimension,
                           embed_keys=keys, **base)
    verdict, median, p5 = verdict_of(cosines)
    return ProbeResult(verdict, len(points), round(median, 4), round(p5, 4), dimension=dimension, embed_keys=keys,
                       minimum=round(min(cosines), 4), **base)


async def _draw(
    vector_db: IVectorDBService, collection: str, org_ids: list[str], scan: _Scan, *, multimodal: bool,
    rng: random.Random, max_scan: int | None, max_scan_seconds: float | None,
) -> list[tuple[str, VectorPoint]]:
    """A uniform random draw (reservoir sampling) over every org's points, reading only the fields that find a point again."""
    reservoir: list[tuple[str, VectorPoint]] = []
    clock = asyncio.get_running_loop().time
    deadline = None if max_scan_seconds is None else clock() + max_scan_seconds
    eligible = 0
    for org in org_ids:
        scan_filter = await vector_db.filter_collection(must={"orgId": org})
        offset = None
        while True:
            if deadline is not None and clock() >= deadline:
                scan.capped = True
                break
            # At the point bound one more point is asked for, not counted: a store can answer a full last page with a
            # cursor (OpenSearch does for every full page), so only an empty answer shows the scan has read everything.
            at_bound = max_scan is not None and scan.seen >= max_scan
            size = 1 if at_bound else (_PAGE if max_scan is None else min(_PAGE, max_scan - scan.seen))
            # Bounded in flight too: a page still being read at the deadline is not waited for (Redis runs it untimed).
            bound = asyncio.timeout_at(deadline)
            try:
                async with bound:
                    page = await vector_db.scroll(collection, scan_filter, size, offset, with_payload=_SCAN_FIELDS)
            except TimeoutError:
                if not bound.expired():
                    raise  # the store's own timeout, not the scan's bound
                scan.capped = True
                break
            if at_bound:
                scan.capped = bool(page.points)
                break
            for point in page.points:
                scan.seen += 1
                meta = point.payload.get("metadata") or {}
                if not meta.get("virtualRecordId") or not meta.get("blockId"):
                    scan.unlocatable += 1
                    continue
                if multimodal and meta.get("blockType") == BlockType.IMAGE.value:
                    continue
                eligible += 1
                if len(reservoir) < _CANDIDATES:
                    reservoir.append((org, point))
                elif (slot := rng.randrange(eligible)) < _CANDIDATES:
                    reservoir[slot] = (org, point)
            if not page.next_offset or page.next_offset == offset:
                break
            offset = page.next_offset
        if scan.capped:
            break
    rng.shuffle(reservoir)
    return reservoir


async def _fetch(
    vector_db: IVectorDBService, collection: str, candidates: list[tuple[str, VectorPoint]],
) -> list[VectorPoint]:
    """The chosen points whole (payload and stored vector), up to ``SAMPLE`` with text, in the draw's order."""
    # shortcut: reads every point of a chosen record's chosen blocks (hundreds for a long block, outside the scan's
    # bound), as the interface has no vector read by point id; upgrade to one when a store adds it.
    points: list[VectorPoint] = []
    for start in range(0, len(candidates), _FETCH_BATCH):
        if len(points) >= SAMPLE:
            break
        batch = candidates[start:start + _FETCH_BATCH]
        found: dict[str, VectorPoint] = {}
        for org in dict.fromkeys(org for org, _ in batch):
            picked = [p for o, p in batch if o == org]
            metas = [p.payload["metadata"] for p in picked]
            wanted = {p.id for p in picked}
            match = await vector_db.filter_collection(must={
                "orgId": org,
                "virtualRecordId": list(dict.fromkeys(m["virtualRecordId"] for m in metas)),
                "blockId": list(dict.fromkeys(m["blockId"] for m in metas)),
            })
            offset = None
            # A block can hold hundreds of points (sentence points beside the whole block): page until every chosen point
            # is found, never sample from the first page, which on pgvector is the oldest.
            while True:
                page = await vector_db.scroll_with_vectors(collection, match, _FETCH_PAGE, offset)
                found.update((p.id, p) for p in page.points if p.id in wanted)
                if wanted <= found.keys() or not page.next_offset or page.next_offset == offset:
                    break
                offset = page.next_offset
        for _, picked in batch:
            point = found.get(picked.id)
            if point is not None and str(point.payload.get("page_content") or "").strip() and len(points) < SAMPLE:
                points.append(point)
    return points


def _unit_floats(vector: object) -> bool:
    if not isinstance(vector, list) or not vector:
        return False
    if not all(isinstance(x, float) and math.isfinite(x) for x in vector):
        return False
    return abs(math.sqrt(math.fsum(x * x for x in vector)) - 1.0) <= _NORM_TOLERANCE


def _cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(math.fsum(y * y for y in b))
    return math.fsum(x * y for x, y in zip(a, b)) / norm if norm else 0.0
