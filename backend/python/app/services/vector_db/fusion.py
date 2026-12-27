"""Reciprocal-rank fusion of a hybrid search's dense and lexical legs, in Python, as Qdrant's server-side fusion computes it.

A point's score is the sum over the legs it appears in of ``1 / (1 + rank)`` with ranks counted from 1 (so a one-leg answer scores
``1 / (2 + index)``, what Qdrant answers for a single prefetch). Ties are broken by id, as :func:`stable_ties` does for a store's own answer (the one implementation;
``QdrantUtils.stable_ties`` calls it), so equal scores come back in the same order every time.
"""

from __future__ import annotations

from operator import attrgetter
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

T = TypeVar("T")

# A leg is read a little past its fusion depth, so a tie at the cut can be seen and read in full before the cut is made.
TIE_MARGIN = 2
# A leg whose margin is all tied with the point at its cut is read again, twice as deep each time, up to this many points.
MAX_TIE_READ = 4096


def rrf(legs: list[list[str]], limit: int, constant: int = 1) -> list[tuple[str, float]]:
    """``(id, score)`` of the best ``limit`` ids over ranked ``legs`` (each a list of ids, best first): ``1 / (constant + rank)`` summed over
    the legs, ranks counted from 1 (Qdrant's fusion is ``constant`` 1; OpenSearch and Redis default to 60)."""
    scores: dict[str, float] = {}
    for leg in legs:
        for index, point_id in enumerate(leg):
            scores[point_id] = scores.get(point_id, 0.0) + 1.0 / (constant + 1 + index)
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


def tie_at_cut(points: list[T], depth: int, asked: int, score: Callable[[T], Any] = attrgetter("score")) -> bool:
    """Whether a leg may hold more points tied with the one at its ``depth`` than the ``asked`` it returned: it returned all it was asked
    for, and its last point scores the same as the point at the cut. Which of the tied points the store returned is then its choice."""
    if depth < 1 or len(points) < asked or len(points) < depth:
        return False
    return score(points[depth - 1]) == score(points[-1])


async def read_leg(
    fetch: Callable[[int], Awaitable[list[T]]],
    depth: int,
    score: Callable[[T], Any] = attrgetter("score"),
    ident: Callable[[T], str] = attrgetter("id"),
) -> list[T]:
    """A leg's best ``depth`` points, the same ones in the same order on every copy of the corpus.

    ``fetch(n)`` answers the store's best ``n``, best first. It is asked for ``depth + TIE_MARGIN``; while the margin is all tied with the
    point at the cut, it is asked again for twice as many, up to ``MAX_TIE_READ`` (a tie that runs past that read is still the store's
    choice). Equal scores are then put in id order and the leg is cut to ``depth``.
    """
    asked = depth + TIE_MARGIN
    while True:
        points = await fetch(asked)
        if asked >= MAX_TIE_READ or not tie_at_cut(points, depth, asked, score):
            return stable_ties(points, score, ident)[:depth]
        asked = min(asked * 2, MAX_TIE_READ)
