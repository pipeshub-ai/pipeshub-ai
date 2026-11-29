"""Block-level scores of one ranked search answer, and their summary per policy and query kind.

Search returns points; a reader cites blocks. The fused points are turned into units in rank order: a unit
is the set of blocks one point stands for (its ``rowBlockIds`` for a group of table rows under C, else its
``blockId``), and a later point standing for the same blocks adds nothing. So under A a block and its
sentence points take one rank, and a C row group takes one rank for all its rows. A query hits at rank r
when the r-th unit holds its target block.

The cost of the coarser units is reported next to the hit rates: the blocks and characters of block
text the top units hand to the reader.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from tests.support.embedding_equivalence import paired_bootstrap_ci

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

KS = (1, 5, 10)
CONTEXT_DEPTH = 10


@dataclass(frozen=True)
class Unit:
    blocks: tuple[str, ...]
    virtual_record_id: str | None


@dataclass(frozen=True)
class Outcome:
    kind: str
    rank: int | None          # 1-based rank of the first unit holding the target block
    record_rank: int | None   # 1-based rank of the first unit of the target record
    units: int                # distinct units in the answer
    context_blocks: int       # blocks in the top CONTEXT_DEPTH units
    context_chars: int        # characters of those blocks' text


def units_from_payloads(payloads: Sequence[Mapping[str, Any]]) -> list[Unit]:
    """Ranked units of points' payloads, given in fused order."""
    out: list[Unit] = []
    seen: set[tuple[str, ...]] = set()
    for payload in payloads:
        meta = payload.get("metadata") or {}
        rows = meta.get("rowBlockIds")
        blocks = tuple(rows) if rows else ((meta["blockId"],) if meta.get("blockId") else ())
        if not blocks or blocks in seen:
            continue
        seen.add(blocks)
        out.append(Unit(blocks, meta.get("virtualRecordId")))
    return out


def outcome(kind: str, units: Sequence[Unit], target_block: str, target_record: str,
            block_chars: Mapping[str, int]) -> Outcome:
    rank = next((i for i, u in enumerate(units, 1) if target_block in u.blocks), None)
    record_rank = next((i for i, u in enumerate(units, 1) if u.virtual_record_id == target_record), None)
    top = units[:CONTEXT_DEPTH]
    blocks = {b for u in top for b in u.blocks}
    return Outcome(kind, rank, record_rank, len(units), len(blocks), sum(block_chars.get(b, 0) for b in blocks))


def _hits(outcomes: Sequence[Outcome], k: int) -> np.ndarray:
    return np.array([o.rank is not None and o.rank <= k for o in outcomes], dtype=float)


def _rr(outcomes: Sequence[Outcome], depth: int = 10) -> np.ndarray:
    return np.array([1.0 / o.rank if o.rank is not None and o.rank <= depth else 0.0 for o in outcomes])


def summarize(outcomes: Sequence[Outcome]) -> dict[str, float | int]:
    if not outcomes:
        return {"n": 0}
    out: dict[str, float | int] = {"n": len(outcomes)}
    for k in KS:
        out[f"hit@{k}"] = float(_hits(outcomes, k).mean())
    out["mrr@10"] = float(_rr(outcomes).mean())
    out["record_hit@10"] = float(np.mean([o.record_rank is not None and o.record_rank <= 10 for o in outcomes]))
    out["mean_units"] = float(np.mean([o.units for o in outcomes]))
    out["mean_context_blocks@10"] = float(np.mean([o.context_blocks for o in outcomes]))
    out["mean_context_chars@10"] = float(np.mean([o.context_chars for o in outcomes]))
    return out


def by_kind(outcomes: Sequence[Outcome]) -> dict[str, list[Outcome]]:
    groups: dict[str, list[Outcome]] = defaultdict(list)
    for o in outcomes:
        groups[o.kind].append(o)
    groups["all"] = list(outcomes)
    return dict(groups)


def paired_delta(baseline: Sequence[Outcome], candidate: Sequence[Outcome], *, margin: float,
                 mrr_margin: float | None = None, seed: int = 0) -> dict[str, Any]:
    """``candidate - baseline`` per query (same queries, same order) for hit@10, MRR@10 and hit@1, with a 95%
    bootstrap interval. ``non_inferior`` holds when the low end of the hit@10 change is above ``-margin`` and
    that of the MRR@10 change above ``-mrr_margin`` (default ``margin``): a sentence point lost under C moves
    the target down the list before it moves it out of the top ten."""
    if len(baseline) != len(candidate):
        raise ValueError("paired outcomes must cover the same queries")
    if not baseline:
        return {"n": 0}
    out: dict[str, Any] = {"n": len(baseline)}
    for name, values in (("hit@10", lambda o: _hits(o, 10)), ("mrr@10", _rr), ("hit@1", lambda o: _hits(o, 1))):
        mean, lo, hi = paired_bootstrap_ci(values(candidate), values(baseline), seed=seed)
        out[name] = {"delta": mean, "ci_lo": lo, "ci_hi": hi}
    mrr_margin = margin if mrr_margin is None else mrr_margin
    out["non_inferior"] = out["hit@10"]["ci_lo"] > -margin and out["mrr@10"]["ci_lo"] > -mrr_margin
    return out
