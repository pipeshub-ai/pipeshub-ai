"""``MemorySearch``: one partition's parts for a query, as the answer every memory tool and hook reads (MEM-V2 V1.4).

Rules this keeps (design 3.4 and 3.6):

- **Single-leg requests, fused here.** Each leg is one plain request to the store; memory fuses the legs' ranks with RRF at
  k = 60. No store's server-side fusion or score scale decides an order, so the same index gives the same order on every
  store.
- **A time filter never empties a result on its own.** Parts said inside the range come first; when fewer than asked, the
  nearest parts outside it follow, marked ``outside_period``.
- **``none`` only when the index has caught up.** Otherwise the answer is ``incomplete`` with the reason
  (``index_lagging``, ``index_rebuilding``); a query that could not be embedded is ``incomplete: dense_unavailable``.
  Coverage is read before and after the store's reads: a reset or rebuild that ran meanwhile makes the answer incomplete.
- **A period the store cannot filter by yet is never read as empty.** While its index lacks or is still filling the said time
  (``FilterFieldNotReady``), the nearest parts are read without the filter and sorted by their own said time, and the answer
  carries ``index_rebuilding``.
- **A store that answered from part of its search says so** (``search_partial``): with results they carry the reason, and
  without any the answer is ``incomplete``, never ``none``.
- **No count of anything withheld**, and nothing here decides who may read a part: the serve gate runs on what this returns.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.modules.memory_index.index import Nearest, Outcome
from app.services.vector_db.errors import FilterFieldNotReady
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.memory_index.index import MemoryHit, MemoryIndex, SaidRange
    from app.modules.memory_index.items import PartitionKey
    from app.modules.memory_index.projector import MemoryEmbedder

RRF_K = 60
MAX_SEARCH_LIMIT = 50


class SearchOutcome(str, Enum):
    RESULTS = "results"
    NONE = "none"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class FoundPart:
    hit: MemoryHit
    # Said outside the range the search asked for: it came back because too few parts inside it matched.
    outside_period: bool = False


@dataclass(frozen=True)
class SearchAnswer:
    """``{outcome: results | none | incomplete, reasons[], items[]}``. Items are ranked, never "all" of anything."""

    outcome: SearchOutcome
    reasons: tuple[str, ...]
    items: tuple[FoundPart, ...]


def rrf(legs: Sequence[Sequence[str]], k: int = RRF_K) -> list[str]:
    """Reciprocal rank fusion: each leg's ranked ids, summed as ``1 / (k + rank)``; ties go to the id, so the order is the
    same whichever store answered."""
    scores: dict[str, float] = {}
    for leg in legs:
        for rank, key in enumerate(leg, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


class MemorySearch:
    def __init__(self, index: MemoryIndex, embedder: MemoryEmbedder, logger: logging.Logger) -> None:
        self._index = index
        self._embedder = embedder
        self._logger = logger

    async def search(
        self, org_id: str, partition: PartitionKey, query: str, *, authority_seq: int, limit: int = 10,
        said: SaidRange | None = None, kinds: Sequence[str] = (),
    ) -> SearchAnswer:
        if not 0 < limit <= MAX_SEARCH_LIMIT:
            raise ValueError(f"a memory search asks for 1 to {MAX_SEARCH_LIMIT} parts")
        coverage = await self._index.coverage(org_id, partition, authority_seq)
        reasons = [coverage.reason] if coverage.outcome is Outcome.INCOMPLETE and coverage.reason else []
        try:
            [vector] = await self._embedder.embed([query])
        except Exception as e:  # any embedder failure is the same answer: the dense leg could not run
            # The provider's text can echo the query: never logged.
            log_failure(self._logger, "memory_search.dense_unavailable", e, include_error_text=False,
                        org_id=org_id, partition_kind=partition.kind)
            return SearchAnswer(SearchOutcome.INCOMPLETE, tuple(dict.fromkeys([*reasons, "dense_unavailable"])), ())
        by_period = True
        try:
            inside = await self._index.nearest(org_id, partition, vector, limit=limit, said=said, kinds=kinds)
        except FilterFieldNotReady as e:
            if said is None:
                raise
            log_failure(self._logger, "memory_search.period_not_ready", e, level=logging.WARNING, include_error_text=False,
                        org_id=org_id, partition_kind=partition.kind)
            by_period, inside = False, Nearest([])
            reasons.append("index_rebuilding")
        partial = bool(inside.partial)
        found = [FoundPart(hit) for hit in _fused([inside.hits])]
        if said is not None and len(found) < limit:
            seen = {part.hit.part_id for part in found}
            # Asked for ``limit`` more than the parts already found: those come back again and are skipped. Without a read of the
            # period itself, as deep as a search goes: the period's parts may not be among the nearest few.
            depth = min(limit + len(seen), MAX_SEARCH_LIMIT * 2) if by_period else MAX_SEARCH_LIMIT * 2
            wider = await self._index.nearest(org_id, partition, vector, limit=depth, kinds=kinds)
            partial = partial or bool(wider.partial)
            more = [FoundPart(hit, outside_period=not said.holds(hit.said_at_ms)) for hit in _fused([wider.hits]) if hit.part_id not in seen]
            found += sorted(more, key=lambda part: part.outside_period)[: limit - len(found)]
        if coverage.outcome is Outcome.COMPLETE and coverage.state is not None:
            after = await self._index.coverage(org_id, partition, authority_seq)
            if after.outcome is not Outcome.COMPLETE or after.state != coverage.state:
                reasons.append(after.reason or "index_rebuilding")
        if partial:
            reasons.append("search_partial")
        reasons = list(dict.fromkeys(reasons))
        if found:
            return SearchAnswer(SearchOutcome.RESULTS, tuple(reasons), tuple(found))
        return SearchAnswer(SearchOutcome.INCOMPLETE if reasons else SearchOutcome.NONE, tuple(reasons), ())


def _fused(legs: Sequence[Sequence[MemoryHit]]) -> list[MemoryHit]:
    by_id = {hit.part_id: hit for leg in legs for hit in leg}
    return [by_id[part_id] for part_id in rrf([[hit.part_id for hit in leg] for leg in legs])]
