"""The code graph build the edge-build runner runs: memory and scratch disk come from what the host has (G-43).

Admission reads the container's headroom (``BuildBudget``) and the scratch volume's free space; with neither it waits
and the repo stays owed (``WaitingOnMemory``, ``ScratchDiskUnavailable``), it never fails and it never refuses a repo
for its size. The build itself is ``partitioned_build.build_partitioned_edges``.
"""
from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.build_cost import BuildCosts
from app.modules.code_graph.facts_source import NodeCodeFactsSource
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.code_graph.symbol_store import ScratchStore, scratch_dir, sweep_stale
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider  # noqa: TC001

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

    from app.modules.code_graph.build_state import BuildState
    from app.modules.code_graph.facts_source import CodeFactsSource

__all__ = ["ScratchDiskUnavailable", "build_repo_edges"]

# Measured on real C++ (Chromium, 400k blocks): the whole index lives in memory at about 5 KB a block, the scratch file
# holds about 2.4 KB a block. Both are only starting estimates for admission; the units are sized from what is observed.
_MEMORY_PER_BLOCK = 5_000
_SCRATCH_PER_BLOCK = 2_600
_DISK_HEADROOM = 1.25
# Of the reservation: a quarter is the scratch cache and a fifth one unit's state; the rest is slack, because the cache
# and the unit are charged in estimated live bytes and the real heap is larger (measured on a 30k-block world).
_CACHE_FRACTION = 0.25
_UNIT_FRACTION = 0.2


class ScratchDiskUnavailable(RuntimeError):
    """The scratch volume cannot hold this build's tables now; the repo stays owed."""


async def build_repo_edges(
    *,
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_group_id: str,
    touched_record_ids: set[str] | None,
    deleted_names: set[str],
    facts_source: CodeFactsSource | None,
    state: BuildState | None = None,
    log: logging.Logger | None = None,
    fence: Callable[[], Awaitable[None]] | None = None,
    persist_selection: Callable[[list[str]], Awaitable[None]] | None = None,
    budget: BuildBudget | None = None,
    directory: str | None = None,
    dry_run: bool = False,
) -> eb.EdgeBuildResult:
    if facts_source is None:     # no stored facts: the node residue is all there is. Still the bounded build, never a resident one.
        facts_source = NodeCodeFactsSource(graph_provider)
    blocks = await graph_provider.count_nodes_by_filters(
        collection=eb.CollectionNames.BLOCKS.value, filters={"orgId": org_id, "recordGroupId": record_group_id})
    budget = budget or BuildBudget()
    reservation = budget.admit(blocks * _MEMORY_PER_BLOCK)
    budget.unit_fraction, budget.hard_ceiling = _UNIT_FRACTION, True
    folder = scratch_dir(directory)
    sweep_stale(folder)
    need = int(blocks * _SCRATCH_PER_BLOCK * _DISK_HEADROOM)
    free = shutil.disk_usage(folder).free
    if free < need:
        raise ScratchDiskUnavailable(f"{free} bytes free in {folder}, a build of {blocks} blocks needs about {need}")
    state = state or None
    selection = state.selection if state is not None else None
    full_retry = selection is not None and "*" in selection
    prior = None if full_retry or selection is None else set(selection)
    costs = BuildCosts(state.full_duration_ms, state.incremental_duration_ms, state.incremental_records) if state else None
    store = ScratchStore(folder, int(reservation * _CACHE_FRACTION))
    try:
        return await build_partitioned_edges(
            graph_provider=graph_provider, org_id=org_id, record_group_id=record_group_id, facts_source=facts_source,
            batch_files=64, partition_files=64, budget=budget, scratch=store, log=log, fence=fence,
            touched_record_ids=None if full_retry else touched_record_ids,
            deleted_names=deleted_names, prior_selection=prior,
            prior_skipped=set(state.skipped) if state else set(), persist_selection=persist_selection, costs=costs, dry_run=dry_run)
    finally:
        store.close()
