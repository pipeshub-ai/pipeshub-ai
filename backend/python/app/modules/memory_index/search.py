"""``MemorySearch``: one partition's parts for a query, as the answer every memory tool and hook reads (MEM-V2 V1.4).

Rules this keeps (design 3.4 and 3.6):

- **Single-leg requests, fused here.** Two legs: dense (the query's embedding) and lexical (BM25: the query's sparse vector
  on a store that keeps them, the stored text on the others). Each is one plain request to the store; memory fuses their
  ranks with RRF at k = 60. No store's server-side fusion or score scale decides an order, so the same index gives the
  same order on every store.
- **A leg that cannot run is named, never read as empty.** A query that could not be embedded runs on the lexical leg alone
  with ``dense_unavailable`` (``lexical_unavailable`` the other way round); with neither the answer is ``incomplete``.
- **A time filter never empties a result on its own.** Parts said inside the range come first; when fewer than asked, the
  nearest parts outside it follow, marked ``outside_period``.
- **``none`` only when the index has caught up.** Otherwise the answer is ``incomplete`` with the reason
  (``index_lagging``, ``index_rebuilding``).
  Coverage is read before and after the store's reads: a reset or rebuild that ran meanwhile makes the answer incomplete.
- **A period the store cannot filter by yet is never read as empty.** While its index lacks or is still filling the said time
  (``FilterFieldNotReady``), the nearest parts are read without the filter and sorted by their own said time, and the answer
  carries ``index_rebuilding``.
- **A store that answered from part of its search says so** (``search_partial``): with results they carry the reason, and
  without any the answer is ``incomplete``, never ``none``.
- **No count of anything withheld**, and nothing here decides who may read a part: the serve gate runs on what this returns.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.modules.memory_index.index import Nearest, Outcome
from app.services.vector_db.errors import FilterFieldNotReady, SpaceMismatch
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    from app.modules.memory_index.index import MemoryHit, MemoryIndex, SaidRange
    from app.modules.memory_index.items import PartitionKey
    from app.modules.memory_index.projector import MemoryEmbedder, SparseMemoryEmbedder
    from app.services.vector_db.models import SparseVector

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
    def __init__(
        self, index: MemoryIndex, embedder: MemoryEmbedder, logger: logging.Logger, sparse: SparseMemoryEmbedder | None = None,
    ) -> None:
        self._index = index
        self._embedder = embedder
        self._logger = logger
        # Only a store that ranks by sparse vectors needs the query's; the others rank the stored text by the query's words.
        self._sparse = sparse

    async def search(
        self, org_id: str, partition: PartitionKey, query: str, *, authority_seq: int, limit: int = 10,
        said: SaidRange | None = None, kinds: Sequence[str] = (), speakers: Sequence[str] = (),
    ) -> SearchAnswer:
        if not 0 < limit <= MAX_SEARCH_LIMIT:
            raise ValueError(f"a memory search asks for 1 to {MAX_SEARCH_LIMIT} parts")
        coverage = await self._index.coverage(org_id, partition, authority_seq, model=self._embedder.model)
        reasons = [coverage.reason] if coverage.outcome is Outcome.INCOMPLETE and coverage.reason else []
        vector, sparse = await asyncio.gather(self._dense_query(query, org_id, partition), self._lexical_query(query, org_id, partition))
        dense_ok, lexical_ok = vector is not None, sparse is not _UNAVAILABLE
        if not dense_ok:
            reasons.append("dense_unavailable")
        if not lexical_ok:
            reasons.append("lexical_unavailable")
        if not dense_ok and not lexical_ok:
            return SearchAnswer(SearchOutcome.INCOMPLETE, tuple(dict.fromkeys(reasons)), ())
        lexical = sparse if isinstance(sparse, _Sparse) else None

        async def legs(depth: int, period: SaidRange | None) -> list[Nearest]:
            reads: list[tuple[str, Awaitable[Nearest]]] = []
            if vector is not None:
                reads.append(("dense_unavailable", self._index.nearest(
                    org_id, partition, vector, limit=depth, said=period, kinds=kinds, speakers=speakers)))
            if lexical_ok:
                reads.append(("lexical_unavailable", self._index.matching(
                    org_id, partition, query, lexical.vector if lexical else None, limit=depth, said=period, kinds=kinds,
                    speakers=speakers)))
            answers = await asyncio.gather(*(read for _, read in reads), return_exceptions=True)
            failed = [(reason, a) for (reason, _), a in zip(reads, answers, strict=True) if isinstance(a, BaseException)]
            # A dense-leg SpaceMismatch occurs on per-org spaces (pgvector) while the retained empty space still holds the
            # outgoing model's dimension before the first new-model write replaces it: treat it as dense_unavailable +
            # index_rebuilding so search falls back to lexical or returns INCOMPLETE instead of failing the request.
            dense_mismatch = [
                (reason, e) for reason, e in failed if reason == "dense_unavailable" and isinstance(e, SpaceMismatch)
            ]
            other_failed = [
                (reason, e) for reason, e in failed if not (reason == "dense_unavailable" and isinstance(e, SpaceMismatch))
            ]
            # One leg out of time while the other answered: its hits are kept and the missing leg named, never read as
            # all there is. Any other failure, or both legs failing (other than a dense SpaceMismatch), fails the search.
            if other_failed and (
                len(failed) == len(answers) or not all(self._index.leg_timed_out(e) for _, e in other_failed)
            ):
                raise next((e for _, e in other_failed if not self._index.leg_timed_out(e)), other_failed[0][1])
            for reason, e in dense_mismatch:
                log_failure(self._logger, "memory_search.dense_space_mismatch", e, level=logging.WARNING,
                            include_error_text=False, org_id=org_id, partition_kind=partition.kind)
                for added in (reason, "index_rebuilding"):
                    if added not in reasons:
                        reasons.append(added)
            for reason, e in other_failed:
                log_failure(self._logger, "memory_search.leg_timed_out", e, level=logging.WARNING, include_error_text=False,
                            org_id=org_id, partition_kind=partition.kind)
                if reason not in reasons:
                    reasons.append(reason)
            return [a for a in answers if not isinstance(a, BaseException)]

        by_period = True
        try:
            inside = await legs(limit, said)
        except FilterFieldNotReady as e:
            if said is None:
                raise
            log_failure(self._logger, "memory_search.period_not_ready", e, level=logging.WARNING, include_error_text=False,
                        org_id=org_id, partition_kind=partition.kind)
            by_period, inside = False, []
            reasons.append("index_rebuilding")
        partial = any(leg.partial for leg in inside)
        found = [FoundPart(hit) for hit in _fused([leg.hits for leg in inside])[:limit]]
        if said is not None and len(found) < limit:
            seen = {part.hit.part_id for part in found}
            # Asked for ``limit`` more than the parts already found: those come back again and are skipped. Without a read of the
            # period itself, as deep as a search goes: the period's parts may not be among the nearest few.
            depth = min(limit + len(seen), MAX_SEARCH_LIMIT * 2) if by_period else MAX_SEARCH_LIMIT * 2
            wider = await legs(depth, None)
            partial = partial or any(leg.partial for leg in wider)
            more = [FoundPart(hit, outside_period=not said.holds(hit.said_at_ms)) for hit in _fused([leg.hits for leg in wider])
                    if hit.part_id not in seen]
            found += sorted(more, key=lambda part: part.outside_period)[: limit - len(found)]
        if coverage.outcome is Outcome.COMPLETE and coverage.state is not None:
            after = await self._index.coverage(org_id, partition, authority_seq, model=self._embedder.model)
            if after.outcome is not Outcome.COMPLETE or after.state != coverage.state:
                reasons.append(after.reason or "index_rebuilding")
        if partial:
            reasons.append("search_partial")
        reasons = list(dict.fromkeys(reasons))
        if found:
            return SearchAnswer(SearchOutcome.RESULTS, tuple(reasons), tuple(found))
        return SearchAnswer(SearchOutcome.INCOMPLETE if reasons else SearchOutcome.NONE, tuple(reasons), ())

    async def _dense_query(self, query: str, org_id: str, partition: PartitionKey) -> list[float] | None:
        try:
            vector = await self._embedder.embed_query(query)
        except Exception as e:  # any embedder failure is the same answer: the dense leg could not run
            # The provider's text can echo the query: never logged.
            log_failure(self._logger, "memory_search.dense_unavailable", e, include_error_text=False,
                        org_id=org_id, partition_kind=partition.kind)
            return None
        return list(vector)

    async def _lexical_query(self, query: str, org_id: str, partition: PartitionKey) -> _Sparse | object | None:
        """The lexical leg's query: the BM25 vector on a store that ranks by one, None where the store ranks the text itself,
        ``_UNAVAILABLE`` when the leg cannot run."""
        if not self._index.keeps_sparse:
            return None
        if self._sparse is None:
            return _UNAVAILABLE
        try:
            return _Sparse(await self._sparse.embed_query(query))
        except Exception as e:
            log_failure(self._logger, "memory_search.lexical_unavailable", e, include_error_text=False,
                        org_id=org_id, partition_kind=partition.kind)
            return _UNAVAILABLE


@dataclass(frozen=True)
class _Sparse:
    vector: SparseVector


_UNAVAILABLE = object()


def _fused(legs: Sequence[Sequence[MemoryHit]]) -> list[MemoryHit]:
    by_id = {hit.part_id: hit for leg in legs for hit in leg}
    return [by_id[part_id] for part_id in rrf([[hit.part_id for hit in leg] for leg in legs])]
