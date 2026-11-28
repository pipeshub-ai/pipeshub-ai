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
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.repo_globals import RepoGlobals, take_repo_globals

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.modules.code_graph.edge_builder import EdgeBuildResult
    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.modules.code_graph.symbol_index import SymbolIndex
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["BindingStore", "MemoryBindingStore", "build_partitioned_edges"]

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
            dict.update(getattr(builder, name), self.maps[name])


def _work(index: SymbolIndex, records: set[str]) -> list[tuple[str, dict]]:
    return [(b, f) for b, row in index.rows.items() if row.record_id in records for f in row.pending_edges]


async def build_partitioned_edges(
    *,
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_group_id: str,
    facts_source: CodeFactsSource,
    batch_files: int,
    partition_files: int,
    selection: set[str] | None = None,
    bindings: BindingStore | None = None,
    log: logging.Logger | None = None,
    fence: Callable[[], Awaitable[None]] | None = None,
) -> EdgeBuildResult:
    """Full build when ``selection`` is None, else the given records (taken once by the caller, before this runs)."""
    log = log or logging.getLogger(__name__)
    fence = fence or eb._no_fence
    store = bindings or MemoryBindingStore()
    files = await eb._scan_repo_files(graph_provider, org_id, record_group_id)
    repo_paths = set(files.paths.values())
    ts_configs = await eb._load_ts_configs(facts_source, org_id, files.paths)
    scan = await eb._index_blocks(graph_provider, org_id, record_group_id, files)
    order = sorted(scan.blocks_by_record, key=lambda r: scan.file_by_record.get(r, ""))
    chosen = set(order) if selection is None else set(selection)
    build_id = None
    result = eb.EdgeBuildResult(blocks=len(scan.rows), files_total=len(order))

    # Repo-wide inputs, once.
    all_facts = await _indexed(graph_provider, org_id, record_group_id, files, facts_source, set(order), result, log)
    probe = eb._Builder(all_facts, org_id, record_group_id, log, repo_paths, ts_configs)
    repo_globals: RepoGlobals = await take_repo_globals(all_facts, probe.imports, org_id, facts_source)
    del all_facts, probe

    def builder_for(index: SymbolIndex) -> eb._Builder:
        b = eb._Builder(index, org_id, record_group_id, log, repo_paths, ts_configs)
        repo_globals.apply(b.imports)
        return b

    for start in range(0, len(order), batch_files):               # phase 3
        batch = set(order[start:start + batch_files])
        index = await _indexed(graph_provider, org_id, record_group_id, files, facts_source, batch, result, log)
        b = await asyncio.to_thread(builder_for, index)
        await asyncio.to_thread(b.resolve_imports, _work(index, batch))
        own = {index.file_by_record.get(r) for r in batch}
        for name in BINDING_MAPS:
            for path, value in dict.items(getattr(b, name)):
                if path in own:
                    store.put(path, {name: value})

    now = int(__import__("time").time() * 1000)
    for start in range(0, len(order), partition_files):           # phase 4
        part = set(order[start:start + partition_files]) & chosen
        if not part:
            continue
        index = await _indexed(graph_provider, org_id, record_group_id, files, facts_source, part, result, log)
        await eb._load_type_tables(facts_source, index, org_id, set(order) - part)
        b = await asyncio.to_thread(builder_for, index)
        build_id = build_id or b.build_id
        b.build_id = build_id
        work = _work(index, part)
        b.result = result

        def resolve(b=b, work=work, part=part) -> list:
            b.resolve_imports(work)
            store.install(b)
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

    if build_id is not None:                                      # phase 5
        await fence()
        result.edges_removed = await eb._delete_previous_edges(
            graph_provider, org_id, record_group_id, eb._source_keys_for(scan, chosen), build_id)
    return result


async def _indexed(graph_provider, org_id, record_group_id, files, facts_source, records, result, log) -> SymbolIndex:
    index = await eb._index_blocks(graph_provider, org_id, record_group_id, files)
    with_blocks = {r for r in records if r in index.blocks_by_record}
    await eb._load_facts(facts_source, index, org_id, with_blocks, eb.EdgeBuildResult(), log)
    return index
