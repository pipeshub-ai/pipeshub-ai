"""Term rarity counted over the points a search may read.

A keyword score weighs a word by how rare it is. Counted over a whole index, that rarity (and an average document length) depends on records
the reader cannot open, so their words would move the order and the scores of the ones they can. A store without a scoped IDF of its own
(Qdrant has one) counts each query word over the points the search's filter admits and passes these weights to a scorer that uses no
statistic of the index.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.vector_db.models import HybridSearchRequest


def established(req: HybridSearchRequest) -> HybridSearchRequest:
    """``req`` over the points whose read access the stamps establish: a deferring scope also admits undecided points, which the graph may
    still hide after the search, so they are searched and never counted."""
    if req.scope_filter is None or not req.scope_filter.defer:
        return req
    return replace(req, scope_filter=replace(req.scope_filter, defer=False))


def is_filtered(req: HybridSearchRequest) -> bool:
    return req.scope_filter is not None or (req.filter is not None and not req.filter.is_empty())


def idf(points: int, holding: int) -> float:
    """BM25's inverse document frequency (the form Lucene and Redis use, never negative)."""
    holding = min(holding, points)
    return math.log(1 + (points - holding + 0.5) / (holding + 0.5))
