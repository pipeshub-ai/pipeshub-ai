"""The search scope read for given virtual record ids against the whole scope cut to them, on any graph store.

``get_accessible_virtual_record_ids(..., virtual_record_ids=W)`` must equal the whole map cut to ``W``, under the same
filters, dates and exclusions, whoever reads it. ``pinned_findings`` asks both for random subsets of a world's virtual
record ids, with one that no record carries, and returns every difference.
"""

from __future__ import annotations

import asyncio
import zlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import random
    from collections.abc import Awaitable, Callable, Sequence

    from .graph import Graph

UNKNOWN_VRID = "no-such-vrid"
# A source window that keeps some records and drops others (``dated``).
WINDOW = {"source_created_after_ms": 30, "source_created_before_ms": 70}


def dated(graph: Graph) -> Graph:
    """The graph with a source creation time on every record, 0..99 by its id, so a time range keeps some and drops others."""
    nodes = [{**n, "props": {**n["props"], "sourceCreatedAtTimestamp": zlib.crc32(n["id"].encode()) % 100}} if n["kind"] == "Record" else n
             for n in graph["nodes"]]
    return {**graph, "nodes": nodes}


def subsets(universe: Sequence[str], rng: random.Random, rounds: int = 2) -> list[list[str]]:
    """A few small random subsets, each with the unknown id half the time, and the whole universe."""
    out = [list(universe)]
    for _ in range(rounds):
        picked = rng.sample(list(universe), rng.randint(1, min(6, len(universe)))) if universe else []
        out.append([*picked, UNKNOWN_VRID] if rng.random() < 0.5 else picked)
    return out


async def pinned_findings(
    read: Callable[..., Awaitable[dict[str, str]]],
    universe: Sequence[str],
    variants: Sequence[dict[str, Any]],
    rng: random.Random,
    *,
    label: str,
    unknown: str = UNKNOWN_VRID,
) -> list[str]:
    """``read(**kwargs)`` is the store's ``get_accessible_virtual_record_ids`` for one viewer. For each variant (filters, time range,
    exclusions), the read for each subset of ``universe`` must equal the whole read cut to it, and an empty subset reads nothing."""
    async def one(variant: dict[str, Any], picks: list[list[str]]) -> list[str]:
        found: list[str] = []
        whole = await read(**variant)
        if await read(**variant, virtual_record_ids=[]) != {}:
            found.append(f"{label} {variant}: an empty pin read something")
        for picked in picks:
            wanted = [unknown if v == UNKNOWN_VRID else v for v in picked]
            want = {v: whole[v] for v in wanted if v in whole}
            got = await read(**variant, virtual_record_ids=wanted)
            if got != want:
                extra = sorted(set(got.items()) - set(want.items()))
                missing = sorted(set(want.items()) - set(got.items()))
                found.append(f"{label} {variant} pinned {sorted(wanted)}: over-admits {extra}, under-admits {missing}")
        return found

    # The variants are read side by side: each read waits on the store, not on this process.
    results = await asyncio.gather(*(one(variant, subsets(universe, rng)) for variant in variants))
    return [line for found in results for line in found]
