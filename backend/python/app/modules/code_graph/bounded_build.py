"""The code graph build the edge-build runner runs: memory and scratch disk come from what the host has.

Admission reads the container's headroom (``BuildBudget``) and the scratch volume's free space; with neither it waits
and the repo stays owed (``WaitingOnMemory``, ``ScratchDiskUnavailable``), it never fails and it never refuses a repo
for its size. The build itself is ``partitioned_build.build_partitioned_edges``.
"""
from __future__ import annotations

import errno
import shutil
import sqlite3
from typing import TYPE_CHECKING, Any

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.build_cost import BuildCosts
from app.modules.code_graph.facts_source import NodeCodeFactsSource
from app.modules.code_graph.partitioned_build import (
    build_partitioned_edges,
    process_rss,
    release_memory,
)
from app.modules.code_graph.symbol_store import (
    ScratchDiskUnavailable,
    ScratchStore,
    reserve_disk,
    scratch_dir,
    scratch_limit,
    sweep_stale,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider  # noqa: TC001

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

    from app.modules.code_graph.build_state import BuildState
    from app.modules.code_graph.facts_source import CodeFactsSource

__all__ = ["ScratchDiskUnavailable", "WorkingSetExceeded", "build_repo_edges"]

# Measured on real C++ (Chromium, 400k blocks): the whole index lives in memory at about 5 KB a block, the scratch file
# holds about 2.4 KB a block. Both are only starting estimates for admission; the units are sized from what is observed.
_MEMORY_PER_BLOCK = 5_000
# A repo is built in process when its estimated working set, with this margin, fits the reservation. The estimate is a
# starting point: the in-process build is watched while it loads (``WorkingSetExceeded``) and handed to the bounded one
# when it outgrows what it reserved.
_IN_PROCESS_MARGIN = 1.2
# The facts read so far are extrapolated once this many files are in; a projection over the reservation by this much trips.
_PROJECT_AFTER_FILES = 32
_PROJECTION_MARGIN = 1.25
_SCRATCH_PER_BLOCK = 2_600
_DISK_HEADROOM = 1.25
# Of the reservation: a quarter is the scratch cache and a fifth one unit's state; the rest is slack, because the cache
# and the unit are charged in estimated live bytes and the real heap is larger (measured on a 30k-block world).
_CACHE_FRACTION = 0.6
_UNIT_FRACTION = 0.12


class WorkingSetExceeded(RuntimeError):
    """The in-process build grew past its reservation before it wrote anything."""


async def build_repo_edges(**kwargs: Any) -> eb.EdgeBuildResult:  # noqa: ANN401
    """Build a repository's edges (see ``_build_repo_edges``); the reservation is given back when the build ends, however it ends."""
    budget = kwargs["budget"] = kwargs.get("budget") or BuildBudget()
    try:
        return await _build_repo_edges(**kwargs)
    finally:
        budget.release()


async def _build_repo_edges(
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
    generation: int | None = None,
) -> eb.EdgeBuildResult:
    if facts_source is None:     # no stored facts: the node residue is all there is. Still the bounded build, never a resident one.
        facts_source = NodeCodeFactsSource(graph_provider)
    blocks = await graph_provider.count_nodes_by_filters(
        collection=eb.CollectionNames.BLOCKS.value, filters={"orgId": org_id, "recordGroupId": record_group_id})
    budget = budget or BuildBudget()
    needed = int(blocks * _MEMORY_PER_BLOCK * _IN_PROCESS_MARGIN)
    reservation = budget.admit(needed)
    state = state or None
    selection = state.selection if state is not None else None
    full_retry = selection is not None and "*" in selection
    prior = None if full_retry or selection is None else set(selection)
    costs = BuildCosts(state.full_duration_ms, state.incremental_duration_ms, state.incremental_records) if state else None
    touched = None if full_retry else touched_record_ids
    generation = ((state.generation or 0) if state is not None else 0) if generation is None else generation
    skipped = set(state.skipped) if state else set()
    resident_base: int | None = None
    if needed <= reservation:
        # It fits: the build that has always run, at its own speed. Watched while it loads, before it writes.
        base = process_rss()
        index_growth = [0]

        def guard(where: str, done: int | None = None, total: int | None = None) -> None:
            growth = process_rss() - base
            if where == "facts begin":
                index_growth[0] = growth
            if growth > reservation:
                raise WorkingSetExceeded(f"the build outgrew its {reservation} byte reservation while {where}")
            if done and total and done >= min(total, _PROJECT_AFTER_FILES):
                # What the facts read so far say about all of them: a repo whose facts are heavier than its blocks
                # are numerous is found out a few files in, not after the last.
                projected = index_growth[0] + (growth - index_growth[0]) * total / done
                if projected > reservation * _PROJECTION_MARGIN:
                    raise WorkingSetExceeded(
                        f"{done} of {total} files' facts project to {int(projected)} bytes, over the {reservation} reserved")

        tripped = ""
        try:
            return await eb.build_code_graph_edges(
                graph_provider=graph_provider, org_id=org_id, record_group_id=record_group_id, facts_source=facts_source,
                touched_record_ids=touched, deleted_names=deleted_names, dry_run=dry_run, log=log, fence=fence,
                prior_selection=prior, prior_skipped=skipped, persist_selection=persist_selection, costs=costs, guard=guard, generation=generation)
        except WorkingSetExceeded as exc:
            tripped = str(exc)
        # Out of the except block: while it runs, the exception's traceback holds the in-process build's frames (the index,
        # the builder, the facts), and nothing it holds can be freed.
        (log or eb.logger).info("Code graph build for %s: %s; building it bounded instead", record_group_id, tripped)
        release_memory(0)
        reservation = budget.admit(needed)
        resident_base = base
    budget.unit_fraction, budget.hard_ceiling = _UNIT_FRACTION, True
    folder = scratch_dir(directory)
    sweep_stale(folder)
    need = int(blocks * _SCRATCH_PER_BLOCK * _DISK_HEADROOM)
    # Free space is shared by every build writing to this directory: claim ours against what the running ones claimed.
    # The volume's own limit where there is one (a Helm emptyDir: the node evicts the pod at its limit, whatever the node's disk has free).
    limit = scratch_limit()
    free_disk = shutil.disk_usage(folder).free
    claim = reserve_disk(folder, need, free_disk if limit is None else min(free_disk, limit))
    try:
        store = ScratchStore(folder, int(reservation * _CACHE_FRACTION), reservation=claim)
    except BaseException:
        claim.release()
        raise
    try:
        return await build_partitioned_edges(
            graph_provider=graph_provider, org_id=org_id, record_group_id=record_group_id, facts_source=facts_source,
            batch_files=64, partition_files=64, budget=budget, scratch=store, log=log, fence=fence,
            touched_record_ids=touched, deleted_names=deleted_names, prior_selection=prior, prior_skipped=skipped,
            persist_selection=persist_selection, costs=costs, dry_run=dry_run, generation=generation,
            base_rss=resident_base)
    except (sqlite3.OperationalError, OSError) as exc:
        if _disk_is_full(exc):      # the volume filled while the build wrote its tables: nothing was deleted, try again later
            raise ScratchDiskUnavailable(f"the scratch volume {folder} filled up during the build: {exc}") from exc
        raise
    finally:
        store.close()


def _disk_is_full(exc: BaseException) -> bool:
    return (isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)) \
        or (isinstance(exc, sqlite3.OperationalError) and "disk is full" in str(exc).lower())
