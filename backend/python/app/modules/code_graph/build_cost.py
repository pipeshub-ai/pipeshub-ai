"""When an incremental build stops paying: the selection size at which a full build is cheaper (G-43).

Both costs are measured on this repo's previous builds and kept on its sync point: how long the last full build took,
and how long the last incremental one took per selected record. No constant: a repo that has not been built both ways
yet is built in full (the full build is always correct and is what an unknown repo needs first).
"""
from __future__ import annotations

from dataclasses import dataclass

__all__ = ["BuildCosts", "crossover"]


@dataclass(frozen=True)
class BuildCosts:
    full_ms: int | None = None          # duration of the last full build
    incremental_ms: int | None = None   # duration of the last incremental build
    incremental_records: int | None = None   # records it selected


def crossover(costs: BuildCosts) -> int | None:
    """The most records an incremental build may select before a full build is cheaper; None when not yet measured."""
    if not costs.full_ms or not costs.incremental_ms or not costs.incremental_records:
        return None
    per_record = costs.incremental_ms / costs.incremental_records
    return max(1, int(costs.full_ms / per_record))


def prefer_full(selected: int, costs: BuildCosts) -> bool:
    limit = crossover(costs)
    return limit is not None and selected > limit
