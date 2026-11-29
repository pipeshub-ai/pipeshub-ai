"""Resolve a repo in path-ordered units instead of all at once (G-43).

Phase 3 (bindings pre-pass): batches of files; per batch the file's own import bindings are computed and kept in a
``BindingStore``. Phase 4 (partitions): per partition the files' facts are resolved reading every file's stored bindings,
with no resolving of other files and no fixed-point loop. Writes are upserts under one build id; the stale edges of the
resolved records are deleted once, at the end (write-all-then-delete-all, as ``build_code_graph_edges`` does).

The repo-wide inputs (the Go module vote) are taken once (``RepoGlobals``) and pinned for every unit.

``IndexSource`` and ``BindingStore`` are the seams the bounded store implements; the defaults here are in memory, so
this module proves the resolution semantics (TC-3) and does not yet bound memory.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.build_cost import BuildCosts, prefer_full
from app.modules.code_graph.repo_globals import RepoGlobals, take_repo_globals
from app.modules.code_graph.symbol_index import SymbolIndex
from app.modules.code_graph.symbol_store import live_size

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.modules.code_graph.edge_builder import EdgeBuildResult
    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.modules.code_graph.build_budget import BuildBudget
    from app.modules.code_graph.symbol_store import ScratchStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["BindingStore", "MemoryBindingStore", "SpillBindingStore", "build_partitioned_edges"]

# The per-file binding maps a resolution reads for files it is not resolving (`_Builder` attributes).
BINDING_MAPS = ("module_imports", "symbol_bindings", "module_bindings", "value_imports", "star_imports",
                "module_binding_sites", "symbol_binding_sites")


class BindingStore(Protocol):
    def put(self, file_path: str, maps: dict[str, object]) -> None: ...
    def install(self, builder: eb._Builder) -> None: ...


@dataclass
class MemoryBindingStore:
    maps: dict[str, dict[str, object]] = field(default_factory=lambda: {m: {} for m in BINDING_MAPS})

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


async def _in_thread(fn, *args):  # noqa: ANN001,ANN202
    """Run CPU work off the event loop; inline under CODE_GRAPH_SYNC_THREADS so a profiler sees it."""
    if os.environ.get("CODE_GRAPH_SYNC_THREADS"):
        return fn(*args)
    return await asyncio.to_thread(fn, *args)


def _work(index: SymbolIndex, records: set[str]) -> list[tuple[str, dict]]:
    """The unit's own facts, read through its records' blocks (not by walking every row of the repo)."""
    return [(b, f) for r in sorted(records) for b in index.blocks_by_record.get(r, ()) for f in index.rows[b].pending_edges]


def _mentions(value: object, paths: set[str], blocks: set[str]) -> bool:
    if isinstance(value, str):
        return value in paths or value in blocks
    if isinstance(value, dict):
        return any(_mentions(k, paths, blocks) or _mentions(v, paths, blocks) for k, v in value.items())
    if isinstance(value, (tuple, list, set, frozenset)):
        return any(_mentions(v, paths, blocks) for v in value)
    return False


def readers_of(bindings: MemoryBindingStore, index: SymbolIndex, skipped: set[str]) -> set[str]:
    """Records whose stored bindings refer to a skipped file or to a block in it.

    A skipped file has no bindings of its own, so a file resolving through it (a re-export, an inherited base) would
    get edges a whole build does not: those files keep the edges they have too, and are reported.
    """
    paths = {index.file_by_record.get(r) or "" for r in skipped} - {""}
    blocks = {b for r in skipped for b in index.blocks_by_record.get(r, ())}
    out: set[str] = set()
    for table in bindings.maps.values():
        for file_path in list(table):
            if file_path in paths:
                continue
            if _mentions(table.get(file_path), paths, blocks):
                record = index.record_by_file.get(file_path)
                if record:
                    out.add(record)
    return out - skipped


_last_release = [0.0]


_UNIT_STATE_FACTOR = 4


def process_rss() -> int:
    """Resident bytes of this process (psutil: Linux, macOS, Windows), 0 when unreadable."""
    try:
        import psutil
        return int(psutil.Process().memory_info().rss)
    except Exception:  # noqa: BLE001
        return 0


def _prefetch(table: Any, keys: Any) -> None:
    """Warm a spilled table for the keys a unit will read; a table held in memory has nothing to warm."""
    warm = getattr(table, "prefetch", None)
    if warm is not None:
        warm(keys)


def _release_memory(min_interval_s: float = 5.0) -> None:
    """Hand what a finished unit freed back to the OS: the allocator keeps freed arenas, and RSS would only ratchet up.
    At most every few seconds, so small units do not pay a full collection each."""
    now = time.monotonic()
    if now - _last_release[0] < min_interval_s:
        return
    _last_release[0] = now
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):    # not glibc (macOS, musl): nothing to trim
        pass


def _forget_memos(index: SymbolIndex) -> None:
    """Per-unit memo tables the resolvers keep on the index (include scopes, namespaces, ...) depend on the facts loaded."""
    for key in [k for k in vars(index) if k.startswith("_")]:
        del index.__dict__[key]
    index.c_paired.clear()
    index.c_visible.clear()


async def build_partitioned_edges(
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
    base_rss = process_rss()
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
            print(f"TRACE {time.monotonic() - started:7.1f}s rss={rss}MB anon={status.get('RssAnon')}MB file={status.get('RssFile')}MB "
                  f"{name} {fields}", flush=True)
        if os.environ.get("CODE_GRAPH_GC_COUNTS") and name in ("bindings batch", "partition"):
            import collections
            now = collections.Counter(type(o).__name__ for o in gc.get_objects())
            grew = {k: v - gc_counts.get(k, 0) for k, v in now.items() if v - gc_counts.get(k, 0) > 5000}
            gc_counts.clear()
            gc_counts.update(now)
            print(f"GC {name} {fields} objects={sum(now.values())} grew={dict(sorted(grew.items(), key=lambda kv: -kv[1])[:6])}",
                  flush=True)
        if os.environ.get("CODE_GRAPH_TRACEMALLOC") and name in ("blocks indexed", "repo globals taken", "bindings batch", "partition"):
            import tracemalloc
            if tracemalloc.is_tracing():
                snap = tracemalloc.take_snapshot().filter_traces(
                    [tracemalloc.Filter(False, tracemalloc.__file__)]).statistics("lineno")
                total = sum(x.size for x in snap)
                top = "; ".join(f"{x.size / 1e6:.1f}MB {x.traceback[0].filename.rsplit('/', 1)[-1]}:{x.traceback[0].lineno}"
                                for x in snap[:10])
                print(f"MEM {name} {fields} total={total / 1e6:.1f}MB top: {top}", flush=True)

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
    ts_configs = await eb._load_ts_configs(facts_source, org_id, files.paths)
    await eb._index_blocks(graph_provider, org_id, record_group_id, files, index)
    pairs = [(index.file_by_record.get(r) or "", r) for r in index.blocks_by_record]
    order: Any = list(scratch.ordered(pairs)) if scratch is not None else [r for _, r in sorted(pairs)]
    del pairs
    phase('blocks indexed', blocks=len(index.rows), files=len(order))
    chosen = set(order) if selection is None else set(selection)
    full = selection is None and touched_record_ids is None
    started_ms = int(time.time() * 1000)
    build_id = None
    result = eb.EdgeBuildResult(blocks=len(index.rows), files_total=len(order))


    shared: list[Any] = []   # the repo-wide tables (import resolution, defs by record and name), built once

    def unit_builder(unit_store: ScratchStore | None) -> eb._Builder:
        b = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs,
                        store=scratch if not shared else None, shared=tuple(shared) or None)
        if not shared:
            shared.extend((b.imports, b._by_record_name, b.re_exports))
            repo_globals.apply(b.imports)
        return b

    unreadable: set[str] = set()   # files whose stored facts could not be read: they keep the edges they have

    async def facts_for(records: set[str]) -> dict[str, object]:
        """Load the records' full facts into the index; returns the rows to put back afterwards."""
        _prefetch(index.blocks_by_record, records)
        _prefetch(index.rows, [b for r in records for b in index.blocks_by_record.get(r, ())])
        keep = {b: index.rows[b] for r in records for b in index.blocks_by_record.get(r, ())}
        unreadable.update(await eb._load_facts(
            facts_source, index, org_id, {r for r in records if r in index.blocks_by_record}, eb.EdgeBuildResult(), log))
        return keep

    async def oversized(records: set[str]) -> set[str]:
        """Files whose facts alone exceed what one unit may hold: they keep their edges and are reported, the rest builds."""
        if budget is None:
            return set()
        limit = await budget.unit_bytes()
        learn_fact_bytes(records)
        return {r for r in records if file_bytes(r) > limit}

    def prefetch_for(work: list[tuple[str, dict]], records: set[str]) -> None:
        """Warm the cache for a unit in a few batched queries: the unit's own blocks, the names its facts refer to, and
        the blocks defining those names (what the resolution ladder will otherwise read one lookup at a time)."""
        if scratch is None:
            return
        own = [b for r in records for b in index.blocks_by_record.get(r, ())]
        names = {f.get("toName") for _, f in work if f.get("toName")}
        _prefetch(index.by_name, names)
        candidates = [b for n in names for b in index.by_name.get(n, ())][:200_000]
        for table in (index.rows, index.file_by_block, index.record_by_block, index.family_by_block,
                      index.callable_blocks, index.type_blocks):
            _prefetch(table, own + candidates)
        by_record = {index.record_by_block.get(b) for b in candidates} - {None}
        _prefetch(index.blocks_by_record, by_record)
        _prefetch(index.file_by_record, by_record)

    def restore(keep: dict[str, object]) -> None:
        for block_id, row in keep.items():
            index.rows[block_id] = row
        _forget_memos(index)

    # Repo-wide inputs, once (the vote streams the Go files' facts; nothing is kept).
    probe = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs, store=scratch)
    repo_globals: RepoGlobals = await take_repo_globals(index, probe.imports, org_id, facts_source)
    repo_globals.apply(probe.imports)
    probe._collect_re_exports()
    shared.extend((probe.imports, probe._by_record_name, probe.re_exports))
    if scratch is not None:
        scratch.rebalance()      # the tables are filled: give each the cache share its data needs

    if touched_record_ids is not None and selection is None:
        # Taken once, from the previous build's edges, before any write; kept durably so a retry can take the union.
        touched = set(touched_record_ids)
        changed = await eb._names_changed_by(graph_provider, index, org_id, touched) | set(deleted_names)
        chosen = await _in_thread(eb._select_reresolve_set, index, touched, changed)
        if touched:
            chosen |= await eb._records_pointing_into(graph_provider, index, org_id, record_group_id, touched)
        dropped = await eb._type_imports_dropped(graph_provider, index, probe.imports, touched)
        chosen = await _in_thread(eb._with_impl_partners, index, chosen, touched, changed, dropped)
        chosen |= eb._under_changed_ts_configs(ts_configs, files.paths, touched, set(deleted_names))
    if not full:
        chosen |= (set(prior_selection or ()) | set(prior_skipped))
    if persist_selection is not None and not dry_run:
        if not full and costs is not None and prefer_full(len(chosen), costs):
            chosen, full = set(order), True       # past the measured crossover a full build is cheaper than this one
        await persist_selection(["*"] if full else sorted(chosen))
    result.files_touched = len(touched_record_ids or ())
    result.files_reresolved = len(chosen)
    skipped: set[str] = set()

    phase('repo globals taken')
    async def unit_files(default: int) -> int:
        """Files in the next unit: fixed, or from the budget (headroom re-read now) and the accounted bytes per file."""
        if budget is None:
            return default
        # A unit holds more than its facts: bindings, memos, edges and the resolution's working sets. Measured on real C++
        # (Chromium, 100k blocks) the process grew about 4 times the unit's accounted facts bytes; ``state_factor`` starts
        # there and follows what each unit really cost.
        state = int(await budget.unit_bytes() * budget.unit_fraction)
        if budget.hard_ceiling:
            # What the reservation still allows: the cache and everything else have grown the process since the start.
            room = base_rss + budget.reservation - process_rss() - int(0.05 * budget.reservation)
            state = min(state, max(room, 0))
        return budget.sizer.files_for(max(1, int(state / state_factor[0])), default)

    fact_bytes = [0.0]   # live bytes per pending fact, learned from a sample of each unit's facts

    def facts_of(records: set[str]) -> list[list[dict]]:
        return [index.rows[b].pending_edges for r in records for b in index.blocks_by_record.get(r, ())]

    def learn_fact_bytes(records: set[str]) -> None:
        sample = [f for lst in facts_of(records) for f in lst][:200]
        if sample:
            per = live_size(sample) / len(sample)
            fact_bytes[0] = per if not fact_bytes[0] else 0.7 * fact_bytes[0] + 0.3 * per

    def file_bytes(record_id: str) -> int:
        return int(sum(len(index.rows[b].pending_edges) for b in index.blocks_by_record.get(record_id, ()))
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

    start = 0
    while start < len(order):                                      # phase 3: bindings (and type tables) of every file
        size = await unit_files(batch_files)
        batch = set(order[start:start + size])
        start += size
        keep = await facts_for(batch)
        too_big = await oversized(batch)
        if too_big:
            skipped |= too_big
            batch -= too_big
        observe(batch)
        unit = scratch_factory() if scratch_factory else None
        b = await _in_thread(unit_builder, unit)
        await _in_thread(b.resolve_imports, _work(index, batch))
        own = {index.file_by_record.get(r) for r in batch}
        for name in BINDING_MAPS:
            for path, value in dict.items(getattr(b, name)):
                if path in own:
                    bindings.put(path, {name: value})
        restore(keep)
        _release_memory()
        phase('bindings batch', done=min(start, len(order)))
        if unit:
            unit.close()

    # Decided before the first write: a store that cannot serve a fifth of the files is presumed down.
    with_blocks = chosen & set(order)
    unknown = unreadable & chosen
    if unknown and len(unknown) >= eb._MIN_MISSING_FACTS_TO_ABORT \
            and len(unknown) > eb._MAX_MISSING_FACTS_SHARE * len(with_blocks):
        raise eb.EdgeBuildAbortedError(
            f"stored facts unreadable for {len(unknown)} of {len(with_blocks)} files; keeping the existing edges")
    readers = readers_of(bindings, index, skipped) if skipped else set()
    result.partial_readers = sorted(readers)
    chosen -= unknown | skipped | readers
    result.facts_missing = len(unknown)
    now = int(time.time() * 1000)
    start = 0
    while start < len(order):                                      # phase 4
        size = await unit_files(partition_files)
        part = set(order[start:start + size]) & chosen
        start += size
        if not part:
            continue
        rss_before = process_rss()
        keep = await facts_for(part)
        too_big = await oversized(part)
        if too_big:
            skipped |= too_big
            part -= too_big
        observe(part)
        unit = scratch_factory() if scratch_factory else None
        b = await _in_thread(unit_builder, unit)
        build_id = build_id or b.build_id
        b.build_id = build_id
        work = _work(index, part)
        prefetch_for(work, part)
        b.result = result

        def resolve(b=b, work=work, part=part) -> list:
            b.resolve_imports(work)
            bindings.install(b)
            b.resolve_rest(work)
            b.resolving = None
            b.link_overrides(part)
            edges = b.prune_dangling()
            return b.tag_callback_calls(edges, b.called_field_records(edges))

        edges = await _in_thread(resolve)
        learn_state_factor(rss_before, part)
        if not dry_run:
            for chunk in eb._chunks(edges):
                await fence()
                await graph_provider.batch_upsert_node_relations([b.edge_document(k, m, now) for k, m in chunk])
            await eb._write_external_refs(graph_provider, b, index, part, fence)
        result.edges_written += len(edges)
        restore(keep)
        _release_memory()
        phase('partition', done=min(start, len(order)), edges=result.edges_written)
        if unit:
            unit.close()

    chosen -= skipped | readers   # a file skipped by a late unit keeps its old edges too
    if build_id is not None and not dry_run:                      # phase 5
        await fence()
        result.edges_removed = await _delete_stale(
            graph_provider, org_id, record_group_id, index, chosen, build_id, started_ms, fence)
    result.skipped_files = sorted(skipped | unknown | readers)
    return result


async def _delete_stale(graph_provider: IGraphDBProvider, org_id: str, record_group_id: str, index: SymbolIndex,
                        records: set[str], build_id: str, written_before: int,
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
                                               written_before=written_before, fence=fence)

    for record_id in sorted(records):
        keys.extend(eb._source_keys_for(index, {record_id}))
        if len(keys) >= 2000:
            removed += await flush()
    return removed + await flush()
