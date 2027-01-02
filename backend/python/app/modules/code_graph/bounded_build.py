"""The code graph build the edge-build runner runs: memory and scratch disk come from what the host has.

Admission reads the container's headroom (``BuildBudget``) and the scratch volume's free space; with neither it waits
and the repo stays owed (``WaitingOnMemory``, ``ScratchDiskUnavailable``), it never fails and it never refuses a repo
for its size. The build itself is ``partitioned_build.build_partitioned_edges``.
"""
from __future__ import annotations

import asyncio
import errno
import shutil
import sqlite3
import weakref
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

# The in-process build is the sliced one (call facts held a slice of files at a time). Measured on a mixed corpus of Python, TypeScript and
# JavaScript (this repository's backend, `tests/perf/code_graph_build/measure.py`, fresh process, default slice of 2,000 files): the
# process grew by 145 MB for 52k blocks, 251 MB for 83k and 390 MB for 126k, about 3.0 to 3.3 KB a block at its peak. A C repository
# measured about 1.4 KB a block at 2.5M blocks (torvalds/linux). The estimate is the highest of these with a margin; it is only an admission
# estimate: the build is watched while it loads and after each slice (``WorkingSetExceeded``) and handed to the bounded one when it outgrows
# what it reserved. The scratch file of a bounded build holds about 2.4 KB a block.
_MEMORY_PER_BLOCK = 3_500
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


class _InProcessSlot:
    """One in-process build at a time per event loop.

    The guard measures the process's resident size, and a process holds one build's pages only: with two in-process builds at once the
    growth of one is the other's too, and no reading of the process says which pages are whose (a build that ends keeps some of its
    pages, and they would be charged to the one still running). Run one at a time, a build's baseline is the process as it is when it
    begins, with whatever an earlier build kept already in it, and its growth since is its own. Two in-process builds had little to gain
    from running together: their resolution is CPU-bound Python under one interpreter lock. A repository too large to be built in
    process is built bounded, and bounded builds run side by side as before. A build that finds the slot busy waits for it without a reservation. A bounded build's growth is in the process too, so one
    that grows beside an in-process build can stop it (it is then built bounded: slower, and it needs scratch disk, but never wrong); the
    growth is not subtracted, since a bounded build's own accounting is not the process's pages.

    The slot is one per event loop. The service runs its builds on one loop (the runner's concurrency slots are loop-bound as well); builds
    on a second loop would overlap and charge each other's growth again."""

    def __init__(self) -> None:
        self._slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Slot] = weakref.WeakKeyDictionary()

    def slot(self) -> _Slot:
        loop = asyncio.get_running_loop()
        if loop not in self._slots:
            self._slots[loop] = _Slot()
        return self._slots[loop]


class _Slot:
    """The slot itself: a first-come ``asyncio.Semaphore(1)`` and the budget of the build that holds it.

    On Python 3.12 the semaphore hands a release to the first waiter without a window in which it reads as free (``locked()`` is true while
    a waiter is queued, and a newcomer queues behind it), and a waiter cancelled as it is handed the slot passes it on. The holder's budget
    is what a build deciding whether to wait leaves out of the host's reservations: its reservation is given back before the waiter
    admits. The pages it touched are not: it keeps some after it ends (and under a cgroup they still count against the headroom the waiter
    admits against), so a build near the edge can wait and still be built bounded."""

    def __init__(self) -> None:
        self.semaphore = asyncio.Semaphore(1)
        self.holder: BuildBudget | None = None

    def busy(self) -> bool:
        return self.semaphore.locked()

    async def acquire(self, budget: BuildBudget) -> None:
        await self.semaphore.acquire()
        self.holder = budget

    async def try_acquire(self, budget: BuildBudget) -> bool:
        """Take the slot if it is free and nobody waits for it: ``Semaphore.acquire`` returns without suspending then, so nothing runs
        between the check and the taking."""
        if self.busy():
            return False
        await self.semaphore.acquire()
        self.holder = budget
        return True

    def release(self) -> None:
        self.holder = None
        self.semaphore.release()


_SLOT = _InProcessSlot()


class WorkingSetExceeded(RuntimeError):
    """The in-process build grew past its reservation: while it loaded, or while it resolved a slice (the slices before it are written; the bounded build
    that follows writes the same generation over them)."""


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
    slot = _SLOT.slot()
    held = False
    if slot.busy() and budget.would_fit(needed, ignoring=slot.holder):
        # It would be built in process, behind another build that is. A build that waits for the slot holds no reservation (the builds
        # admitted meanwhile are sized against the host without it); it reserves once it has the slot, against the host as it is.
        await slot.acquire(budget)
        held = True
    try:
        reservation = budget.admit(needed)       # one admission per build
    except BaseException:
        if held:
            slot.release()
        raise
    if not held and needed <= reservation and await slot.try_acquire(budget):    # free, and nothing yields between the admission and this
        held = True
    state = state or None
    selection = state.selection if state is not None else None
    full_retry = selection is not None and "*" in selection
    # A full retry names no file but the ones with no blocks left, which a full build does not otherwise reach.
    prior = None if selection is None else set(selection) - {"*"}
    costs = BuildCosts(state.full_duration_ms, state.incremental_duration_ms, state.incremental_records) if state else None
    touched = None if full_retry else touched_record_ids
    prior_go_modules = state.go_modules if state is not None else None
    generation = ((state.generation or 0) if state is not None else 0) if generation is None else generation
    skipped = set(state.skipped) if state else set()
    resident_base: int | None = None
    base = 0      # 0: unreadable (a process never has none resident)
    if held:
        base = process_rss() if needed <= reservation else 0      # the baseline is read with the slot held
        if base <= 0:
            slot.release()         # not built in process after all (the host changed while it waited), or it cannot be watched
    if needed <= reservation and base > 0:
        # It fits: the build that has always run, at its own speed. Watched while it loads and after each slice, before it writes more. A
        # process whose resident size cannot be read cannot be watched: it is built bounded, not trusted to stay inside its reservation.
        index_growth = [0]
        turned_full = [False]

        def guard(where: str, done: int | None = None, total: int | None = None) -> None:
            if where == "full build":
                turned_full[0] = True       # an incremental build past a slice of files is built whole, in slices
                return
            now = process_rss()
            if now <= 0:
                raise WorkingSetExceeded(f"the process's resident size became unreadable while {where}")
            growth = now - base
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
                prior_selection=prior, prior_skipped=skipped, persist_selection=persist_selection, costs=costs, guard=guard, generation=generation, prior_go_modules=prior_go_modules)
        except WorkingSetExceeded as exc:
            tripped = str(exc)
        finally:
            # Out of the except block above (while it runs, the exception's traceback holds the build's frames): what the build gives back
            # is given back before the next in-process build takes its baseline.
            release_memory(0)
            slot.release()
        # Out of the except block, whose traceback held the in-process build's frames (the index, the builder, the facts).
        (log or eb.logger).info("Code graph build for %s: %s; building it bounded instead", record_group_id, tripped)
        if turned_full[0]:
            # It wrote slices of every file and persisted a full selection: the bounded build is a full one too, or the files outside
            # the incremental selection would keep the stale edges it was turned full to remove.
            touched = None
        reservation = budget.admit(needed)
        resident_base = base
    budget.unit_fraction, budget.hard_ceiling = _UNIT_FRACTION, True
    folder = directory or "the scratch directory"
    need = int(blocks * _SCRATCH_PER_BLOCK * _DISK_HEADROOM)
    # Free space is shared by every build writing to this directory: claim ours against what the running ones claimed.
    # The volume's own limit where there is one (a Helm emptyDir: the node evicts the pod at its limit, whatever the node's disk has free).
    limit = scratch_limit()
    try:
        folder = scratch_dir(directory)
        sweep_stale(folder)
        claim = reserve_disk(folder, need, lambda: shutil.disk_usage(folder).free, limit)
        try:
            store = ScratchStore(folder, int(reservation * _CACHE_FRACTION), reservation=claim, limit=limit)
        except BaseException:
            claim.release()
            raise
    except (sqlite3.OperationalError, OSError) as exc:
        if _disk_is_full(exc):      # no room to make the scratch files: a wait, like a volume that fills later
            raise ScratchDiskUnavailable(f"the scratch volume {folder} has no room to set up the build: {exc}") from exc
        raise
    try:
        return await build_partitioned_edges(
            graph_provider=graph_provider, org_id=org_id, record_group_id=record_group_id, facts_source=facts_source,
            batch_files=64, partition_files=64, budget=budget, scratch=store, log=log, fence=fence,
            touched_record_ids=touched, deleted_names=deleted_names, prior_selection=prior, prior_skipped=skipped,
            persist_selection=persist_selection, costs=costs, dry_run=dry_run, generation=generation,
            base_rss=resident_base, prior_go_modules=prior_go_modules)
    except (sqlite3.OperationalError, OSError) as exc:
        if _disk_is_full(exc):      # the volume filled while the build wrote its tables: nothing was deleted, try again later
            raise ScratchDiskUnavailable(f"the scratch volume {folder} filled up during the build: {exc}") from exc
        raise
    finally:
        store.close()


def _disk_is_full(exc: BaseException) -> bool:
    return (isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)) \
        or (isinstance(exc, sqlite3.OperationalError) and "disk is full" in str(exc).lower())
