"""Reciprocal-rank fusion of a hybrid search's dense and lexical legs, in Python, as Qdrant's server-side fusion computes it.

A point's score is the sum over the legs it appears in of ``1 / (1 + rank)`` with ranks counted from 1 (so a one-leg answer scores
``1 / (2 + index)``, what Qdrant answers for a single prefetch). Ties are broken by id, as :func:`stable_ties` does for a store's own answer (the one implementation;
``QdrantUtils.stable_ties`` calls it), so equal scores come back in the same order every time.
"""

from __future__ import annotations

from operator import attrgetter
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

T = TypeVar("T")


def rrf(legs: list[list[str]], limit: int) -> list[tuple[str, float]]:
    """``(id, score)`` of the best ``limit`` ids over ranked ``legs`` (each a list of ids, best first)."""
    scores: dict[str, float] = {}
    for leg in legs:
        for index, point_id in enumerate(leg):
            scores[point_id] = scores.get(point_id, 0.0) + 1.0 / (2 + index)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


def stable_ties(
    points: list[T],
    score: Callable[[T], Any] = attrgetter("score"),
    ident: Callable[[T], str] = attrgetter("id"),
) -> list[T]:
    """The store's order, with each run of equal scores put in id order.

    A store orders equal scores by where the points happen to sit (insertion order, segment layout), so two copies of
    one corpus, or one corpus before and after a merge, answer a tie differently. No direction is imposed: only equal
    scores, whose order the store does not fix, are reordered. Which points make the cut-off is not decided here.
    """
    out: list[T] = []
    start = 0
    while start < len(points):
        end = start + 1                 # a NaN score equals nothing, itself included: it is a run of one, never an empty one
        while end < len(points) and score(points[end]) == score(points[start]):
            end += 1
        out.extend(sorted(points[start:end], key=lambda p: str(ident(p))) if end - start > 1 else points[start:end])
        start = end
    return out
