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
import logging
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.modules.code_graph import edge_builder as eb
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


def _work(index: SymbolIndex, records: set[str]) -> list[tuple[str, dict]]:
    return [(b, f) for b, row in index.rows.items() if row.record_id in records for f in row.pending_edges]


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

    def phase(name: str, **fields: object) -> None:
        log.info("code graph build phase %s after %.1fs %s", name, time.monotonic() - started, fields)
        if os.environ.get("CODE_GRAPH_BUILD_TRACE"):
            print(f"TRACE {time.monotonic() - started:7.1f}s {name} {fields}", flush=True)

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
    build_id = None
    result = eb.EdgeBuildResult(blocks=len(index.rows), files_total=len(order))


    shared: list[Any] = []   # the repo-wide tables (import resolution, defs by record and name), built once

    def unit_builder(unit_store: ScratchStore | None) -> eb._Builder:
        b = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs,
                        store=scratch if not shared else None, shared=tuple(shared) or None)
        if not shared:
            shared.extend((b.imports, b._by_record_name))
            repo_globals.apply(b.imports)
        return b

    async def facts_for(records: set[str]) -> dict[str, object]:
        """Load the records' full facts into the index; returns the rows to put back afterwards."""
        keep = {b: index.rows[b] for r in records for b in index.blocks_by_record.get(r, ())}
        await eb._load_facts(facts_source, index, org_id, {r for r in records if r in index.blocks_by_record},
                             eb.EdgeBuildResult(), log)
        return keep

    def restore(keep: dict[str, object]) -> None:
        for block_id, row in keep.items():
            index.rows[block_id] = row
        _forget_memos(index)

    # Repo-wide inputs, once (the vote streams the Go files' facts; nothing is kept).
    probe = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs, store=scratch)
    repo_globals: RepoGlobals = await take_repo_globals(index, probe.imports, org_id, facts_source)
    repo_globals.apply(probe.imports)
    shared.extend((probe.imports, probe._by_record_name))

    phase('repo globals taken')
    async def unit_files(default: int) -> int:
        """Files in the next unit: fixed, or from the budget (headroom re-read now) and the accounted bytes per file."""
        return default if budget is None else await budget.files_for_next_unit(default)

    def observe(records: set[str]) -> None:
        if budget is not None:
            live = sum(live_size(index.rows[b].pending_edges) for r in records for b in index.blocks_by_record.get(r, ()))
            budget.sizer.observe(len(records), live)

    start = 0
    while start < len(order):                                      # phase 3: bindings (and type tables) of every file
        size = await unit_files(batch_files)
        batch = set(order[start:start + size])
        start += size
        keep = await facts_for(batch)
        observe(batch)
        unit = scratch_factory() if scratch_factory else None
        b = await asyncio.to_thread(unit_builder, unit)
        await asyncio.to_thread(b.resolve_imports, _work(index, batch))
        own = {index.file_by_record.get(r) for r in batch}
        for name in BINDING_MAPS:
            for path, value in dict.items(getattr(b, name)):
                if path in own:
                    bindings.put(path, {name: value})
        restore(keep)
        phase('bindings batch', done=min(start, len(order)))
        if unit:
            unit.close()

    now = int(time.time() * 1000)
    start = 0
    while start < len(order):                                      # phase 4
        size = await unit_files(partition_files)
        part = set(order[start:start + size]) & chosen
        start += size
        if not part:
            continue
        keep = await facts_for(part)
        observe(part)
        unit = scratch_factory() if scratch_factory else None
        b = await asyncio.to_thread(unit_builder, unit)
        build_id = build_id or b.build_id
        b.build_id = build_id
        work = _work(index, part)
        b.result = result

        def resolve(b=b, work=work, part=part) -> list:
            b.resolve_imports(work)
            bindings.install(b)
            b.resolve_rest(work)
            b.resolving = None
            b.link_overrides(part)
            edges = b.prune_dangling()
            return b.tag_callback_calls(edges, b.called_field_records(edges))

        edges = await asyncio.to_thread(resolve)
        for chunk in eb._chunks(edges):
            await fence()
            await graph_provider.batch_upsert_node_relations([b.edge_document(k, m, now) for k, m in chunk])
        await eb._write_external_refs(graph_provider, b, index, part, fence)
        result.edges_written += len(edges)
        restore(keep)
        phase('partition', done=min(start, len(order)), edges=result.edges_written)
        if unit:
            unit.close()

    if build_id is not None:                                      # phase 5
        await fence()
        result.edges_removed = await eb._delete_previous_edges(
            graph_provider, org_id, record_group_id, eb._source_keys_for(index, chosen), build_id)
    return result
