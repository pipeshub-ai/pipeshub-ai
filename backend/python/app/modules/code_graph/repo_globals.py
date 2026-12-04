"""Inputs a build derives from the whole repo, taken once and handed to every step that resolves part of it.

Some resolution inputs are not a property of one file: Go's module path per go.mod is a majority vote over every
import in the repo (``ImportResolution.learn_go_modules``). A build step that votes over the files it happens to be
resolving (an incremental build's touched files, a batch, a partition) gets a different answer than a whole build
and writes edges a whole build does not. ``RepoGlobals`` is the one place that decides where each such input comes
from, so a build resolves any subset of the repo against the same values.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config.constants.arangodb import RecordRelations

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.modules.code_graph.import_resolution import ImportResolution
    from app.modules.code_graph.symbol_index import SymbolIndex

__all__ = ["RepoGlobals", "take_repo_globals"]

# Records whose facts are read per request while the vote is gathered; the facts are dropped after each.
_VOTE_BATCH = 200


@dataclass(frozen=True)
class RepoGlobals:
    # go.mod folder -> module path, voted over every Go import of the repo; None when the repo has no Go.
    go_modules: dict[str, str] | None = None

    def apply(self, imports: ImportResolution) -> None:
        if self.go_modules is not None:
            imports.pin_go_modules(self.go_modules)


async def _go_specifiers(index: SymbolIndex, org_id: str, facts_source: CodeFactsSource | None) -> Iterable[str]:
    go_records = sorted({row.record_id for block_id, row in index.rows.items()
                         if index.family_by_block.get(block_id) == "go"})
    if facts_source is None:
        return [fact.get("toName") or "" for record_id in go_records for block_id in (index.blocks_by_record[record_id] or ())
                for fact in index.rows[block_id].pending_edges
                if fact.get("relation") == RecordRelations.IMPORTS_FROM.value]
    specifiers: set[str] = set()
    for start in range(0, len(go_records), _VOTE_BATCH):
        loaded = await facts_source.load(org_id, set(go_records[start:start + _VOTE_BATCH]))
        for facts in loaded.values():
            for edges in facts.pending_edges.values():
                specifiers.update(fact.get("toName") or "" for fact in edges
                                  if fact.get("relation") == RecordRelations.IMPORTS_FROM.value)
    return specifiers


async def take_repo_globals(index: SymbolIndex, imports: ImportResolution, org_id: str,
                            facts_source: CodeFactsSource | None) -> RepoGlobals:
    """Vote once, over the whole repo's imports, using ``imports`` (which knows the repo's go.mod folders and Go
    packages) to count them. Facts are streamed in batches, never held together."""
    if not imports.has_go():
        return RepoGlobals()
    imports.learn_go_modules(await _go_specifiers(index, org_id, facts_source))
    return RepoGlobals(go_modules=imports.go_modules)
