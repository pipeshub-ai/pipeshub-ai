"""The blocks nothing counts as calling, when the list of callers that do not count is as large as the connector.

A block is uncalled when EVERY caller is in the list of callers that do not count (the caller's file is unreadable to the
user). "Every caller is in the list" cannot be decided in chunks of the list by intersecting what each chunk leaves uncalled,
but it can by counting: the chunks of the list are disjoint, so the number of a block's callers found in all the chunks adds up
to the number it has exactly when every caller is in the list. Each statement then carries one chunk, and a page of blocks.

This module is the algorithm; a provider supplies the two reads (``read_candidates``, ``count_callers``) and a chunk size.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_CHUNK = 50000  # keys of the list one statement carries, where the store has no measure of its own


@dataclass(frozen=True)
class Candidate:
    """A block in key order, its document, and how many callers (links of the wanted kinds) it has."""

    key: str
    doc: dict[str, Any]
    callers: int


# The next ``limit`` blocks after ``after`` in key order, each with its number of callers.
ReadCandidates = Callable[[str | None, int], Awaitable[list[Candidate]]]
# For these blocks (by key) and one chunk of the list: how many of each block's callers are in the chunk.
CountCallers = Callable[[Sequence[str], Sequence[str]], Awaitable[dict[str, int]]]


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def find_uncalled(
    read_candidates: ReadCandidates,
    count_callers: CountCallers,
    uncounted: Iterable[str],
    *,
    limit: int,
    after: str | None,
    chunk: int,
) -> list[dict[str, Any]]:
    """The documents of the first ``limit`` blocks after ``after`` all of whose callers are in ``uncounted``, in key order."""
    if limit < 1 or chunk < 1:
        raise ValueError("limit and chunk must be positive")
    keys = list(dict.fromkeys(k for k in uncounted if k))  # disjoint chunks: a key twice would be counted twice
    found: list[dict[str, Any]] = []
    cursor = after
    while len(found) < limit:
        page = await read_candidates(cursor, limit)
        if not page:
            break
        seen = {c.key: 0 for c in page}
        undecided = [c.key for c in page if c.callers > 0]
        for part in _chunks(keys, chunk):
            if not undecided:
                break
            for key, n in (await count_callers(undecided, part)).items():
                seen[key] += n
            totals = {c.key: c.callers for c in page}
            undecided = [k for k in undecided if seen[k] < totals[k]]  # one that has all its callers counted needs no more chunks
        found += [c.doc for c in page if seen[c.key] == c.callers]
        if len(page) < limit:
            break
        cursor = page[-1].key
    return found[:limit]
