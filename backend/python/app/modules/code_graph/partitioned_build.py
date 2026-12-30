"""Resolve a repo in path-ordered units instead of all at once.

Phase 3 (bindings pre-pass): batches of files; per batch the file's own import bindings are computed and kept in a
``BindingStore``. Phase 4 (partitions): per partition the files' facts are resolved reading every file's stored bindings,
with no resolving of other files and no fixed-point loop. Writes are upserts under one build id; the stale edges of the
resolved records are deleted once, at the end (write-all-then-delete-all, as ``build_code_graph_edges`` does).

The repo-wide inputs (the Go module vote) are taken once (``RepoGlobals``) and pinned for every unit.

``IndexSource`` and ``BindingStore`` are the seams the bounded store implements; the defaults here are in memory, so
this module proves the resolution semantics and does not yet bound memory.
"""
from __future__ import annotations

import contextvars
import gc
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import RecordRelations
from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.build_cost import BuildCosts, prefer_full
from app.modules.code_graph.repo_globals import RepoGlobals, take_repo_globals
from app.modules.code_graph.symbol_index import SymbolIndex
from app.modules.code_graph.symbol_store import Table, live_size

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.modules.code_graph.build_budget import BuildBudget
    from app.modules.code_graph.edge_builder import EdgeBuildResult
    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.modules.code_graph.symbol_store import ScratchStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# A build's phase trace (CODE_GRAPH_BUILD_TRACE) goes to this logger, which a harness attaches a handler to; nothing is
# printed.
trace = logging.getLogger("code_graph.trace")

__all__ = ["BindingStore", "MemoryBindingStore", "SpillBindingStore", "build_partitioned_edges"]

# The per-file binding maps a resolution reads for files it is not resolving (`_Builder` attributes).
BINDING_MAPS = ("module_imports", "symbol_bindings", "module_bindings", "value_imports", "star_imports",
                "module_binding_sites", "symbol_binding_sites", "module_binding_at")


class BindingStore(Protocol):
    def put(self, file_path: str, maps: dict[str, object]) -> None: ...
    def install(self, builder: eb._Builder) -> None: ...


@dataclass
class MemoryBindingStore:
    maps: dict[str, dict[str, object]] = field(default_factory=lambda: {m: Table() for m in BINDING_MAPS})

    def put(self, file_path: str, maps: dict[str, object]) -> None:
        for name, value in maps.items():
            self.maps[name][file_path] = value

    def install(self, builder: eb._Builder) -> None:
        for name in BINDING_MAPS:
            getattr(builder, name).backing = self.maps[name]


class SpillBindingStore(MemoryBindingStore):
    """The pre-pass's per-file bindings, kept in the build's scratch store behind a byte-bounded cache."""

    def __init__(self, store: ScratchStore) -> None:
        self.maps = {m: store.dict(.04) for m in BINDING_MAPS}


async def _in_thread(fn, *args):  # noqa: ANN001, ANN002, ANN202
    """Run CPU work off the event loop; inline under CODE_GRAPH_SYNC_THREADS so a profiler sees it."""
    if os.environ.get("CODE_GRAPH_SYNC_THREADS"):
        return fn(*args)
    return await eb._off_loop(fn, *args)       # a cancelled build waits for the thread before it closes the store the thread uses


def _work(index: SymbolIndex, records: set[str]) -> list[tuple[str, dict]]:
    """The unit's own facts, read through its records' blocks (not by walking every row of the repo), in the whole build's order."""
    return eb.record_work(index, records)


# The least a unit may be sized to, as a share of the budget's own floor (64 MiB by default: 2 MiB of facts).
_ALLOWANCE_FLOOR_DIVISOR = 32
_LOAD_CHUNK = 16     # files whose facts are read at a time while a unit is filled


_IMPORT_RELATIONS = eb._MODULE_RELATIONS | {RecordRelations.IMPORTS.value}


def import_work(index: SymbolIndex, record_id: str) -> list[tuple[str, dict]]:
    """The file's import facts in block order: all that binds anything, and the edges the file's imports write."""
    return [(b, f) for b in (index.blocks_by_record[record_id] or ()) for f in index.rows[b].pending_edges
            if f.get("relation") in _IMPORT_RELATIONS]


def _cluster_root(index: SymbolIndex, block_id: str) -> str:
    """A function nested in a function or method is resolved with its owner (the owner is credited with its calls)."""
    for _ in range(16):
        row = index.rows[block_id]
        parent = index.rows[row.parent_block_id] if row is not None and row.parent_block_id else None
        if row is None or parent is None or row.kind != "function" or parent.kind not in ("function", "method"):
            return block_id
        block_id = row.parent_block_id
    return block_id


def giant_steps(index: SymbolIndex, record_id: str, facts_per_step: int) -> list[tuple[list, list]]:
    """The steps one oversized file is resolved in: ``(import facts, other facts)`` each, in the order that keeps the whole
    build's result. The first step has the file's imports and its file-level facts (they all write from the file, so they
    stay in one step in block order); the rest hold clusters of blocks, in block order, of about ``facts_per_step`` facts."""
    blocks = list((index.blocks_by_record[record_id] or ()))
    file_level: list[tuple[str, dict]] = []
    clusters: dict[str, list[tuple[str, dict]]] = {}
    for block in blocks:
        for fact in index.rows[block].pending_edges:
            if fact.get("relation") in _IMPORT_RELATIONS:
                continue
            if fact.get("fromKind") == "record":
                file_level.append((block, fact))
            else:
                clusters.setdefault(_cluster_root(index, block), []).append((block, fact))
    position = {b: i for i, b in enumerate(blocks)}
    steps: list[tuple[list, list]] = [(import_work(index, record_id), file_level)]
    current: list[tuple[str, dict]] = []
    for facts in clusters.values():
        current.extend(facts)
        if len(current) >= facts_per_step:
            steps.append(([], current))
            current = []
    if current or len(steps) == 1:
        steps.append(([], current))
    # Within a step the facts keep the whole build's order (a cluster's blocks may be spread over the file).
    return [(imp, sorted(fs, key=lambda bf: position[bf[0]]) if number else fs) for number, (imp, fs) in enumerate(steps)]


_last_release = [0.0]


_UNIT_STATE_FACTOR = 4
# A unit warms the rows of the blocks its calls may name: for names defined at most this often, up to this many rows.
_PREFETCH_NAME_MAX = 64
_PREFETCH_ROWS_MAX = 20_000


def process_rss() -> int:
    """Resident bytes of this process (psutil: Linux, macOS, Windows), 0 when unreadable."""
    try:
        import psutil
        return int(psutil.Process().memory_info().rss)
    except Exception:
        return 0


def _prefetch(table: Any, keys: Any, cap: int | None = None) -> set:  # noqa: ANN401
    """Warm a spilled table for the keys a unit will read; a table held in memory has nothing to warm. With ``cap`` (a list table), the keys
    that hold more than ``cap`` entries are left cold and returned."""
    warm = getattr(table, "prefetch", None)
    if warm is None:
        return set()
    return warm(keys) or set() if cap is None else warm(keys, cap=cap)


def release_memory(min_interval_s: float = 5.0, full: bool = True) -> None:  # noqa: FBT001, FBT002
    """Hand what a finished unit freed back to the OS: the allocator keeps freed arenas, and RSS would only ratchet up.
    At most every few seconds, so small units do not pay a pass each. A full collection walks the whole heap (18 % of a
    400k build when the long-lived index objects are in it), so a unit's release collects the young generations only unless
    ``full`` (the RSS ceiling is near, or a failed in-process build must be given back)."""
    now = time.monotonic()
    if min_interval_s and now - _last_release[0] < min_interval_s:
        return
    _last_release[0] = now
    if full:
        gc.collect()
    else:
        gc.collect(1)
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):    # not glibc (macOS, musl): nothing to trim
        pass


# Memos the resolvers keep on the index that depend on the facts a unit has loaded (a file's includes are read from its
# facts): forgotten when the unit ends. Every other memo (``_c_files``, ``_c_basenames``, ``_namespaces``,
# ``_rust_crates``, ``_py_top_level``) is a function of the scan (paths, names, kinds) and lives for the build: rebuilding
# them per unit made the passes over the file table grow with units x files.
_UNIT_MEMOS = ("_c_includes", "_c_scope", "_c_scope_sets", "_c_units")


def _forget_memos(index: SymbolIndex) -> None:
    for key in _UNIT_MEMOS:
        index.__dict__.pop(key, None)
    for namespaces in index.__dict__.get("_namespaces", {}).values():
        namespaces.scope.clear()        # a hook's per-file scope, which reads the file's facts
    index.c_paired.clear()
    index.c_visible.clear()


async def _build_partitioned_edges(
    *,
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_group_id: str,
    facts_source: CodeFactsSource,
    batch_files: int,
    partition_files: int,
    selection: set[str] | None = None,
    scratch: ScratchStore | None = None,
    scratch_factory: Callable[[], ScratchStore] | None = None,
    budget: BuildBudget | None = None,
    touched_record_ids: set[str] | None = None,
    deleted_names: set[str] = frozenset(),
    prior_selection: set[str] | None = None,
    prior_skipped: set[str] = frozenset(),
    persist_selection: Callable[[list[str]], Awaitable[None]] | None = None,
    costs: BuildCosts | None = None,
    dry_run: bool = False,
    log: logging.Logger | None = None,
    fence: Callable[[], Awaitable[None]] | None = None,
    generation: int = 0,
    base_rss: int | None = None,
    prior_go_modules: dict[str, str] | None = None,
) -> EdgeBuildResult:
    """Full build when ``selection`` is None, else the given records (taken once by the caller, before this runs).

    With ``scratch`` the repo-sized tables (symbol index, file tables, bindings) live in it; ``scratch_factory`` makes
    the per-unit stores for the units' own tables (dropped after each unit). Without them everything is in memory.
    """
    log = log or logging.getLogger(__name__)
    fence = fence or eb._no_fence
    started = time.monotonic()
    gc_counts: dict[str, int] = {}

    sql_seen = [0]
    base_rss = process_rss() if base_rss is None else base_rss      # a fallback measures from before its failed in-process try
    state_factor = [float(_UNIT_STATE_FACTOR)]

    def phase(name: str, **fields: object) -> None:
        if scratch is not None:
            fields = {**fields, "sql_calls": scratch.calls - sql_seen[0]}
            sql_seen[0] = scratch.calls
        log.info("code graph build phase %s after %.1fs %s", name, time.monotonic() - started, fields)
        if os.environ.get("CODE_GRAPH_BUILD_TRACE"):
            with open("/proc/self/statm") as f:
                rss = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // (1 << 20)
            with open("/proc/self/status") as f:
                status = {line.split(":")[0]: int(line.split()[1]) // 1024 for line in f
                          if line.startswith(("RssAnon", "RssFile"))}
            trace.info("%s", f"TRACE {time.monotonic() - started:7.1f}s rss={rss}MB anon={status.get('RssAnon')}MB file={status.get('RssFile')}MB "
                  f"{name} {fields}")
            if scratch is not None and name in ("blocks indexed", "repo globals taken", "partition"):
                for row in scratch.report():
                    if row["faults"] or row["used"] > 1_000_000:
                        trace.info("%s", f"  SPILL {row}")
        if os.environ.get("CODE_GRAPH_GC_COUNTS") and name in ("bindings batch", "partition"):
            import collections
            now = collections.Counter(type(o).__name__ for o in gc.get_objects())
            grew = {k: v - gc_counts.get(k, 0) for k, v in now.items() if v - gc_counts.get(k, 0) > 5000}
            gc_counts.clear()
            gc_counts.update(now)
            trace.info("%s", f"GC {name} {fields} objects={sum(now.values())} grew={dict(sorted(grew.items(), key=lambda kv: -kv[1])[:6])}")
        if os.environ.get("CODE_GRAPH_TRACEMALLOC") and name in ("blocks indexed", "repo globals taken", "bindings batch", "partition"):
            import tracemalloc
            if tracemalloc.is_tracing():
                snap = tracemalloc.take_snapshot().filter_traces(
                    [tracemalloc.Filter(False, tracemalloc.__file__)]).statistics("lineno")
                total = sum(x.size for x in snap)
                top = "; ".join(f"{x.size / 1e6:.1f}MB {x.traceback[0].filename.rsplit('/', 1)[-1]}:{x.traceback[0].lineno}"
                                for x in snap[:10])
                trace.info("%s", f"MEM {name} {fields} total={total / 1e6:.1f}MB top: {top}")

    files = await eb._scan_repo_files(graph_provider, org_id, record_group_id, scratch)
    if scratch is not None:
        repo_paths: Any = scratch.set(.05)
        for path in files.paths.values():
            repo_paths.add(path)
        index = SymbolIndex.spilled(scratch)
        bindings: MemoryBindingStore = SpillBindingStore(scratch)
    else:
        repo_paths = set(files.paths.values())
        index = SymbolIndex()
        bindings = MemoryBindingStore()
    phase('files scanned', files=len(files.paths))
    ts_configs, ts_held = await eb._load_ts_configs(facts_source, org_id, files.paths)
    await eb._index_blocks(graph_provider, org_id, record_group_id, files, index)
    # Edges written on behalf of a type by the files that impl it: the first file (in ``order``) to write one keeps it.
    claimed: Any = scratch.set(.02) if scratch is not None else Table()
    claimed.tracked = False       # the build's own bookkeeping, written while units run
    pairs = [(index.file_by_record[r] or "", r) for r in index.blocks_by_record]
    order: Any = list(scratch.ordered(pairs)) if scratch is not None else [r for _, r in sorted(pairs)]
    del pairs
    phase('blocks indexed', blocks=len(index.rows), files=len(order))
    chosen = set(order) if selection is None else set(selection)
    full = selection is None and touched_record_ids is None
    build_id = None
    result = eb.EdgeBuildResult(blocks=len(index.rows), files_total=len(order))


    shared: list[Any] = []   # the repo-wide tables (import resolution, defs by record and name), built once

    def unit_builder(unit_store: ScratchStore | None) -> eb._Builder:
        b = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs,
                        store=scratch if not shared else None, shared=tuple(shared) or None, generation=generation)
        if not shared:
            shared.extend((b.imports, b._by_record_name, b.re_exports))
            repo_globals.apply(b.imports)
        if lacking_records:
            b.track_unreadable(lacking_paths, lacking_records)
        return b

    unreadable: set[str] = set()   # files whose stored facts could not be read: they keep the edges they have
    # What the pre-pass could not read, as the files' paths and record ids: a unit's resolution that reads one of them is noted, and the
    # file it was resolving keeps the edges it has (empty until the pre-pass is done; filled once, so every unit sees the same).
    lacking_records: set[str] = set()
    lacking_paths: set[str] = set()

    async def facts_for(records: set[str]) -> dict[str, object]:
        """Load the records' full facts into the index; returns the rows to put back afterwards."""
        _prefetch(index.blocks_by_record, records)
        _prefetch(index.rows, [b for r in records for b in (index.blocks_by_record[r] or ())])
        keep = {} if hasattr(index.rows, "pin") else {b: index.rows[b] for r in records for b in (index.blocks_by_record[r] or ())}
        unreadable.update(await eb._load_facts(
            facts_source, index, org_id, {r for r in records if (index.blocks_by_record[r] is not None)}, eb.EdgeBuildResult(), log))
        return keep

    async def oversized(records: set[str]) -> set[str]:
        """Files whose facts alone exceed what one unit may hold: they keep their edges and are reported, the rest builds."""
        if budget is None:
            return set()
        limit = await budget.unit_bytes()
        learn_fact_bytes(records)
        return {r for r in records if file_bytes(r) > limit}

    # Repo-wide inputs, once (the vote streams the Go files' facts; nothing is kept).
    probe = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs, store=scratch)
    repo_globals: RepoGlobals = await take_repo_globals(index, probe.imports, org_id, facts_source)
    if held_files := ts_held | repo_globals.held:
        facts_source = eb._Withheld(facts_source, held_files, repo_globals.exempt)
    repo_globals.apply(probe.imports)
    result.go_modules = eb._vote_kept(repo_globals, prior_go_modules)
    probe._collect_re_exports()
    shared.extend((probe.imports, probe._by_record_name, probe.re_exports))
    if scratch is not None:
        scratch.rebalance()      # the tables are filled: give each the cache share its data needs

    if touched_record_ids is not None and selection is None:
        # Taken once, from the previous build's edges, before any write; kept durably so a retry can take the union.
        touched = set(touched_record_ids)
        changed = await eb._names_changed_by(graph_provider, index, org_id, touched) | set(deleted_names)
        chosen = await _in_thread(eb._select_reresolve_set, index, touched, changed)
        chosen |= eb._go_package_importers(index, probe.imports, touched)
        chosen |= eb._go_vote_importers(index, repo_paths, prior_go_modules, result.go_modules)
        if touched:
            chosen |= await eb._records_pointing_into(graph_provider, index, org_id, record_group_id, touched)
        dropped = await eb._type_imports_dropped(graph_provider, index, probe.imports, touched)
        chosen = await _in_thread(eb._with_impl_partners, index, chosen, touched, changed, dropped)
        chosen |= eb._under_changed_ts_configs(ts_configs, files.paths, touched, set(deleted_names), ts_held)
    if not full:
        chosen |= (set(prior_selection or ()) | set(prior_skipped))
    else:
        # a full retry: files emptied since their edges were written, whether an earlier selection named them or an earlier build skipped them
        chosen |= eb.cleanup_only(index, set(prior_selection or ()) | set(prior_skipped))
    if persist_selection is not None and not dry_run:
        if not full and costs is not None and prefer_full(len(chosen), costs):
            # Past the measured crossover a full build is cheaper than this one. A selected file with no blocks left is in no block
            # table but still owes the removal of its old record-to-record edges: kept, and persisted beside the "*" for a retry.
            chosen, full = set(order) | eb.cleanup_only(index, chosen), True
        await persist_selection(["*", *sorted(eb.cleanup_only(index, chosen))] if full else sorted(chosen))
    result.files_touched = len(touched_record_ids or ())
    result.files_reresolved = len(chosen)
    result.full = full
    phase('repo globals taken')
    def near_ceiling() -> bool:
        """Whether a full collection and a trim are worth their cost now: the process is at four fifths of its ceiling."""
        return budget is not None and budget.reservation > 0 and process_rss() > base_rss + 0.8 * budget.reservation

    async def facts_allowance() -> int | None:
        """Bytes of facts one unit may hold (None without a budget): what the reservation still allows, over the factor
        a unit's whole state is of its facts."""
        if budget is None:
            return None
        # A unit holds more than its facts: bindings, memos, edges and the resolution's working sets. Measured on real C++
        # (Chromium, 100k blocks) the process grew about 4 times the unit's accounted facts bytes; ``state_factor`` starts
        # there and follows what each unit really cost.
        state = int(await budget.unit_bytes() * budget.unit_fraction)
        if budget.hard_ceiling:
            # What the reservation still allows: the cache and everything else have grown the process since the start.
            room = base_rss + budget.reservation - process_rss() - int(0.05 * budget.reservation)
            state = min(state, max(room, 0))
        # A floor of whole small files: RSS near the ceiling (the allocator keeps what it freed) must not shrink the unit to a
        # byte, which would split every file into steps of one fact.
        return max(budget.floor_bytes // _ALLOWANCE_FLOOR_DIVISOR, 1, int(state / state_factor[0]))

    async def unit_files(default: int) -> int:
        """Files in the next unit: fixed, or from the budget (headroom re-read now) and the accounted bytes per file."""
        allowance = await facts_allowance()
        return default if allowance is None else budget.sizer.files_for(allowance, default)

    fact_bytes = [0.0]   # live bytes per pending fact, learned from a sample of each unit's facts

    def facts_of(records: set[str]) -> list[list[dict]]:
        return [index.rows[b].pending_edges for r in records for b in (index.blocks_by_record[r] or ())]

    def learn_fact_bytes(records: set[str]) -> None:
        sample = [f for lst in facts_of(records) for f in lst][:200]
        if sample:
            per = live_size(sample) / len(sample)
            fact_bytes[0] = per if not fact_bytes[0] else 0.7 * fact_bytes[0] + 0.3 * per

    def file_bytes(record_id: str) -> int:
        return int(sum(len(index.rows[b].pending_edges) for b in (index.blocks_by_record[record_id] or ()))
                   * fact_bytes[0])

    def learn_state_factor(rss_before: int, records: set[str]) -> None:
        """What the unit cost against its accounted facts: shrinks the next unit when it cost more than allowed."""
        facts = sum(file_bytes(r) for r in records)
        grew = process_rss() - rss_before
        if budget is not None and facts > 0 and grew > 0:
            state_factor[0] = min(24.0, max(2.0, 0.5 * state_factor[0] + 0.5 * grew / facts))

    def observe(records: set[str]) -> None:
        if budget is not None:
            learn_fact_bytes(records)
            budget.sizer.observe(len(records), sum(file_bytes(r) for r in records))

    def give_back(records: list[str], keep: dict[str, object]) -> None:
        """Let go of the facts read for files this unit has no room for: they are loaded again by the unit that takes them."""
        # A file given back was read for nothing yet: a read that failed was not the unit's verdict on it (the next unit reads it again).
        unreadable.difference_update(records)
        blocks = [b for r in records for b in (index.blocks_by_record[r] or ())]
        unpin = getattr(index.rows, "unpin", None)
        if unpin is not None:
            unpin(blocks)
        else:
            for block_id in blocks:
                if block_id in keep:
                    index.rows[block_id] = keep.pop(block_id)

    async def load_window(window: list[str], only: set[str] | None) -> tuple[list[str], dict[str, object], int, list[str]]:
        """Read the facts of a window of files a few at a time, and stop when the unit is full.

        Returns the files to resolve together, the rows to put back, how much of the window this unit took (the rest is the
        next unit's), and the files whose facts alone exceed what one unit may hold (a file is never skipped for its size:
        ``resolve_giant`` takes it a few blocks at a time). The size is checked after every few files, while the unit is
        being filled, so the unit never holds more than one file past its allowance.
        """
        todo = [r for r in window if only is None or r in only]
        allowance = await facts_allowance()
        taken: list[str] = []
        giants: list[str] = []
        keep: dict[str, object] = {}
        used = 0
        consumed = len(window)
        at = 0
        while at < len(todo):
            chunk = todo[at:at + _LOAD_CHUNK]
            at += len(chunk)
            keep.update(await facts_for(set(chunk)))
            if allowance is None:
                taken.extend(chunk)
                continue
            learn_fact_bytes(set(chunk))
            stop = False        # the unit ends in this chunk for a reason other than its allowance
            for position, record_id in enumerate(chunk):
                if taken and used >= allowance:
                    at -= len(chunk) - position          # the allowance is spent: the rest of this chunk is the next unit's
                    give_back(chunk[position:], keep)
                    break
                size = file_bytes(record_id)
                if size > allowance:
                    if taken:
                        # The files before it resolve first (the whole build keeps the first fact in path order): the unit ends before
                        # the giant, which the next unit takes first.
                        at -= len(chunk) - position
                        give_back(chunk[position:], keep)
                        stop = True
                        break
                    giants.append(record_id)
                    # Its facts stay resident until it is resolved: the unit stops here, and the files read after it in this chunk are
                    # let go (the next unit reads them), so a window of giants is never resident together.
                    if position + 1 < len(chunk):
                        at -= len(chunk) - position - 1
                        give_back(chunk[position + 1:], keep)
                    stop = True
                    break
                taken.append(record_id)
                used += size
            if (used >= allowance or stop) and at < len(todo):
                consumed = window.index(todo[at])
                break
        return taken, keep, consumed, giants

    def bound_builder() -> eb._Builder:
        nonlocal build_id
        b = unit_builder(None)
        build_id = build_id or b.build_id
        b.build_id = build_id
        b.result = result
        return b

    async def bind_giant(record_id: str) -> None:
        """Pre-pass of a file too big for a unit: only its imports bind anything, so only they are read."""
        b = await _in_thread(unit_builder, None)
        await _in_thread(b.resolve_imports, import_work(index, record_id))
        own = index.file_by_record[record_id]
        for name in BINDING_MAPS:
            for path, value in dict.items(getattr(b, name)):
                if path == own:
                    bindings.put(path, {name: value})

    def claim(b: eb._Builder, edges: list) -> list:
        """Drop the owner-sourced edges an earlier file already wrote (the whole build keeps the first fact's data)."""
        if not b.owner_sourced:
            return edges
        kept = []
        for edge in edges:
            if edge[0] in b.owner_sourced:
                if claimed[edge[0]] is not None:
                    continue
                claimed[edge[0]] = True
            kept.append(edge)
        return kept

    async def resolve_giant(record_id: str, written_at: int, *, probe: bool = False) -> bool:
        """A file whose facts do not fit a unit: its blocks are resolved a group at a time, so the facts are never held
        beyond one file's and the working state beyond one group's. The edges are the whole build's: imports and
        file-level facts first, then each group of blocks (closures stay with their owner), the overrides last, and an
        edge a group meets again that an earlier one wrote keeps the earlier one's data (the whole build keeps the first).

        With ``probe`` nothing is claimed or written: the steps only run, and the answer is whether the file read something the pre-pass
        could not read (a dependency's bindings or type table). The caller then keeps the file's edges and does not resolve it for real."""
        allowance = await facts_allowance() or 1
        steps = giant_steps(index, record_id, max(1, int(allowance / max(fact_bytes[0], 1.0))))
        written: set[int] = set()
        heritage: dict[tuple, tuple] = {}     # the overrides are derived from the file's heritage edges, written by earlier steps
        refs: dict[str, set[str]] = {}
        last: eb._Builder | None = None
        read_lacking = False
        for number, (imports, facts) in enumerate(steps):
            b = await _in_thread(bound_builder)
            final = number == len(steps) - 1
            if scratch is not None:
                prefetch_for(facts + imports, set(), {block for block, _ in facts})

            def resolve(b=b, imports=imports, facts=facts, final=final) -> list:  # noqa: ANN001
                if imports:
                    b.resolve_imports(imports)
                bindings.install(b)
                b.resolve_rest(facts)
                b.resolving = None
                if final:
                    for key, meta in heritage.items():
                        b.edges.setdefault(key, meta)
                    b.link_overrides({record_id})
                edges = b.prune_dangling()
                return b.tag_callback_calls(edges, b.called_field_records(edges))

            edges = [e for e in await _in_thread(resolve) if hash(e[0]) not in written]
            if probe:
                read_lacking = read_lacking or record_id in b.readers_of(lacking_records)
                # the overrides of the last step come from the heritage the earlier steps found: the probe sees them as the real pass will
                heritage.update((key, meta) for key, meta in edges if key[2] in eb._TYPE_RELATIONS)
                last = b
                _forget_memos(index)
                release_memory(full=near_ceiling())
                continue
            edges = claim(b, edges)
            heritage.update((key, meta) for key, meta in edges if key[2] in eb._TYPE_RELATIONS)
            written.update(hash(e[0]) for e in edges)
            for block, found in b.external_refs_by_block.items():
                refs.setdefault(block, set()).update(found)
            if not dry_run:
                for chunk in eb._chunks(edges):
                    await fence()
                    await eb._write_edges_as_owner(graph_provider, [b.edge_document(k, m, written_at) for k, m in chunk], fence)
            result.edges_written += len(edges)
            last = b
            _forget_memos(index)
            release_memory(full=near_ceiling())
        if last is not None and not dry_run and not probe:      # a probe only reads: it must not replace the file's stored references with none
            last.external_refs_by_block = refs
            await eb._write_external_refs(graph_provider, last, index, {record_id}, fence)
        if not probe:
            phase('giant file resolved', steps=len(steps), edges=result.edges_written)
        return read_lacking

    def prefetch_for(work: list[tuple[str, dict]], records: set[str], blocks: set[str] | None = None) -> None:
        """Warm the cache for a unit in a few batched queries: the unit's own blocks, the names its facts refer to, and
        the blocks defining those names (what the resolution ladder will otherwise read one lookup at a time)."""
        if scratch is None:
            return
        own = list(blocks) if blocks is not None else [b for r in records for b in (index.blocks_by_record[r] or ())]
        names = {f.get("toName") for _, f in work if f.get("toName")}
        common = _prefetch(index.by_name, names, cap=_PREFETCH_NAME_MAX)   # a name many blocks define is not read here: the ladder reads it if it needs it
        # Only the names few blocks define: the ladder reads those candidates' rows. A name a thousand blocks define
        # is left unresolved by a bare call or read through the file's own bindings, and loading every one of its rows
        # for every unit costs a repo-sized read per unit (quadratic in the repo).
        candidates: list[str] = []
        for n in names:
            if n in common:
                continue
            defined = index.candidates(n)
            if len(defined) <= _PREFETCH_NAME_MAX:
                candidates.extend(defined)
            if len(candidates) >= _PREFETCH_ROWS_MAX:
                break
        for table in (index.rows, index.file_by_block, index.record_by_block, index.family_by_block):
            _prefetch(table, own + candidates)
        by_record = {index.record_by_block[b] for b in candidates} - {None}
        _prefetch(index.blocks_by_record, by_record)
        _prefetch(index.file_by_record, by_record)

    def restore(keep: dict[str, object]) -> None:
        unpin = getattr(index.rows, "unpin_all", None)
        if unpin is not None:
            unpin()              # the unit's facts were never written to the rows table: nothing to put back
        else:
            for block_id, row in keep.items():
                index.rows[block_id] = row
        _forget_memos(index)

    start = 0
    while start < len(order):                                      # phase 3: bindings (and type tables) of every file
        size = await unit_files(batch_files)
        loaded, keep, consumed, giants = await load_window(order[start:start + size], None)
        start += consumed
        for record_id in giants:
            await bind_giant(record_id)
        batch = set(loaded)
        if batch:
            observe(batch)
            unit = scratch_factory() if scratch_factory else None
            b = await _in_thread(unit_builder, unit)
            await _in_thread(b.resolve_imports, _work(index, batch))
            own = {index.file_by_record[r] for r in batch}
            for name in BINDING_MAPS:
                for path, value in dict.items(getattr(b, name)):
                    if path in own:
                        bindings.put(path, {name: value})
            if unit:
                unit.close()
        restore(keep)
        release_memory(full=near_ceiling())
        phase('bindings batch', done=min(start, len(order)))

    # Decided before the first write: a store that cannot serve a fifth of the files is presumed down.
    with_blocks = chosen & set(order)
    unknown = unreadable & chosen
    if eb._store_presumed_down(unknown, len(with_blocks), facts_source):
        raise eb.EdgeBuildAbortedError(
            f"stored facts unreadable for {len(unknown)} of {len(with_blocks)} files; keeping the existing edges")
    unknown |= eb.impl_owner_files(index, unknown) & chosen      # an impl no one could read owes its type's file its heritage edges
    chosen -= unknown
    lacking_records |= unreadable
    lacking_paths |= {index.file_by_record[r] or "" for r in unreadable}
    # What the scan and the pre-pass built lives until the build ends: out of the collector's view, so a unit's collection
    # costs the unit's own garbage, not the repo's.
    gc.collect()
    _freeze()
    if scratch is not None:
        scratch.end_unit()
        for table in scratch.tables:
            table.distinct = 0       # the working set is measured over the partitions, not the scan and the pre-pass
        scratch.begin_units()
    now = int(time.time() * 1000)
    start = 0
    while start < len(order):                                      # phase 4
        size = await unit_files(partition_files)
        window = order[start:start + size]
        loaded, keep, consumed, giants = await load_window(window, chosen)
        start += consumed
        # A blob the pre-pass read can fail now: that file has no facts in this unit, so it is not resolved and not cleaned up (its node
        # residue holds no calls: resolving it would delete the edges it has), and it is owed like a file the pre-pass could not read.
        late = unreadable & chosen
        if late:
            chosen -= late
            unknown |= late
        part = set(loaded) - late
        giants = [g for g in giants if g not in late]
        for record_id in giants:
            if lacking_records and await resolve_giant(record_id, now, probe=True):
                # It read what the pre-pass could not (resolved once without writing to find out): it keeps the edges it has and is owed.
                chosen.discard(record_id)
                unknown.add(record_id)
                continue
            await resolve_giant(record_id, now)
        if not part:
            restore(keep)
            continue
        rss_before = process_rss()
        observe(part)
        unit = scratch_factory() if scratch_factory else None

        async def run_unit(files: set[str], unit=unit) -> tuple[eb._Builder, list]:  # noqa: ANN001
            nonlocal build_id
            b = await _in_thread(unit_builder, unit)
            build_id = build_id or b.build_id
            b.build_id = build_id
            work = _work(index, files)
            prefetch_for(work, files)
            b.result = result

            def resolve() -> list:
                b.resolve_imports(work)
                bindings.install(b)
                b.resolve_rest(work)
                b.resolving = None
                b.link_overrides(files)
                edges = b.prune_dangling()
                return b.tag_callback_calls(edges, b.called_field_records(edges))

            return b, await _in_thread(resolve)

        b, edges = await run_unit(part)
        if lacking_records:
            # A file that read what the pre-pass could not (a dependency's import bindings, a type table) would be written without it and lose
            # edges a build that read it keeps: it keeps the edges it has, is owed, and the unit is resolved again without it. What the
            # first run counted in the result stays counted (a rare case, and a statistic).
            stale = b.readers_of(lacking_records) & part
            if stale:
                chosen -= stale
                unknown |= stale
                part -= stale
                b, edges = await run_unit(part) if part else (b, [])
        edges = claim(b, edges)
        learn_state_factor(rss_before, part)
        if not dry_run:
            for chunk in eb._chunks(edges):
                await fence()
                await eb._write_edges_as_owner(graph_provider, [b.edge_document(k, m, now) for k, m in chunk], fence)
            await eb._write_external_refs(graph_provider, b, index, part, fence)
        result.edges_written += len(edges)
        restore(keep)
        release_memory(full=near_ceiling())
        if scratch is not None:
            scratch.end_unit()
        phase('partition', done=min(start, len(order)), edges=result.edges_written)
        if unit:
            unit.close()

    if scratch is not None:
        scratch.end_units()
    if not dry_run:                                               # phase 5
        # A selection of files with no blocks left runs no unit: the build still owes the removal of their old edges.
        build_id = build_id or uuid.uuid4().hex
        await fence()
        owners = eb.impl_owner_files(index, unknown) & chosen          # an impl skipped since the pre-pass: its type's file keeps its heritage edges
        chosen -= owners
        unknown |= owners
        result.edges_removed = await _delete_stale(
            graph_provider, org_id, record_group_id, index, chosen, build_id, generation + 1, fence)
    result.facts_missing = len(unknown)
    result.skipped_files = sorted(unknown)
    result.duration_s = time.monotonic() - started
    if scratch is not None:
        result.store = scratch.totals()
    return result


_FROZEN = [0]                                   # builds in this process holding the collector's freeze
_FROZEN_LOCK = threading.Lock()
_FROZE_HERE: contextvars.ContextVar[bool] = contextvars.ContextVar("code_graph_froze", default=False)


def _freeze() -> None:
    """Take this build's hold on the collector's freeze (the first holder freezes). Two builds in one process share the freeze: one
    finishing must not thaw what the other still depends on."""
    with _FROZEN_LOCK:
        if not _FROZE_HERE.get():
            _FROZE_HERE.set(True)
            if _FROZEN[0] == 0:
                gc.freeze()
            _FROZEN[0] += 1


def _thaw() -> None:
    """Give the hold back, however the build ended (the last holder thaws)."""
    with _FROZEN_LOCK:
        if _FROZE_HERE.get():
            _FROZE_HERE.set(False)
            _FROZEN[0] -= 1
            if _FROZEN[0] == 0:
                gc.unfreeze()


async def build_partitioned_edges(**kwargs: Any) -> EdgeBuildResult:  # noqa: ANN401
    """Full build when ``selection`` is None, else the given records (see ``_build_partitioned_edges``). The collector's
    view is restored when the build ends, however it ends: objects frozen out of it for the units would never be freed."""
    try:
        return await _build_partitioned_edges(**kwargs)
    finally:
        _thaw()


async def _delete_stale(graph_provider: IGraphDBProvider, org_id: str, record_group_id: str, index: SymbolIndex,
                        records: set[str], build_id: str, before_generation: int,
                        fence: Callable[[], Awaitable[None]]) -> int:
    """The final pass: delete the selected records' edges that another build wrote, a few thousand source keys at a time
    (a list of every block key of a large repo is repo-sized), never an edge written since this build began."""
    removed, keys = 0, []

    async def flush() -> int:
        nonlocal keys
        if not keys:
            return 0
        chunk, keys = keys, []
        return await eb._delete_previous_edges(graph_provider, org_id, record_group_id, chunk, build_id,
                                               before_generation=before_generation, fence=fence)

    for record_id in sorted(records):
        keys.extend(eb._source_keys_for(index, {record_id}))
        if len(keys) >= 2000:
            removed += await flush()
    return removed + await flush()
