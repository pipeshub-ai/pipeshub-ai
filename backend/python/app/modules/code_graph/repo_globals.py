"""Inputs a build derives from the whole repo, taken once and handed to every step that resolves part of it.

Some resolution inputs are not a property of one file: Go's module path per go.mod is a majority vote over every
import in the repo (``ImportResolution.learn_go_modules``). A build step that votes over the files it happens to be
resolving (an incremental build's touched files, a batch, a partition) gets a different answer than a whole build
and writes edges a whole build does not. ``RepoGlobals`` is the one place that decides where each such input comes
from, so a build resolves any subset of the repo against the same values.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config.constants.arangodb import RecordRelations

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.modules.code_graph.facts_source import CodeFactsSource
    from app.modules.code_graph.import_resolution import ImportResolution
    from app.modules.code_graph.symbol_index import SymbolIndex

__all__ = ["RepoGlobals", "take_repo_globals"]

logger = logging.getLogger(__name__)

# Records whose facts are read per request while the vote is gathered; the facts are dropped after each. Small, because the reader
# keeps every record of a request until it returns (it bounds how many reads run at once, not what they hold).
_VOTE_BATCH = 16
# Extra reads of the records a request left out. A record can be left out by a transient read failure, and a vote missing a record is
# pinned for the whole build: a 2-1 majority read as 1-1 would bind the repo's imports differently from every other build.
_VOTE_RETRIES = 2


@dataclass(frozen=True)
class RepoGlobals:
    # go.mod folder -> module path, voted over every Go import of the repo; None when the repo has no Go.
    go_modules: dict[str, str] | None = None
    # Files whose resolution read an input that could not be read (every Go file when one stayed unreadable for the vote):
    # they keep the edges they have and are owed, the rest of the repo builds.
    held: frozenset[str] = frozenset()
    # Of ``held``, the Go files that were read: held only so no file resolves against a vote that missed one.
    exempt: frozenset[str] = frozenset()

    def apply(self, imports: ImportResolution) -> None:
        if self.go_modules is not None:
            imports.pin_go_modules(self.go_modules)


async def _go_specifiers(index: SymbolIndex, org_id: str,
                         facts_source: CodeFactsSource | None) -> tuple[Iterable[str], frozenset[str], frozenset[str]]:
    """The Go imports to vote over, the Go files to hold (all of them when one could not be read), and which of those were read."""
    go_records = sorted({row.record_id for block_id, row in index.rows.items()
                         if index.family_by_block.get(block_id) == "go"})
    if facts_source is None:
        return [fact.get("toName") or "" for record_id in go_records for block_id in (index.blocks_by_record[record_id] or ())
                for fact in index.rows[block_id].pending_edges
                if fact.get("relation") == RecordRelations.IMPORTS_FROM.value], frozenset(), frozenset()
    specifiers: set[str] = set()
    unreadable: set[str] = set()
    usable: set[str] = set()
    for start in range(0, len(go_records), _VOTE_BATCH):
        wanted = set(go_records[start:start + _VOTE_BATCH])
        loaded = await facts_source.load(org_id, wanted)
        for _ in range(_VOTE_RETRIES):
            if not (left_out := {r for r in wanted if r not in loaded or loaded[r].read_failed}):
                break
            # The retry's answer replaces each retried entry: a failure it now finds absent is no longer a failure.
            loaded = {r: f for r, f in loaded.items() if r not in left_out} | await facts_source.load(org_id, left_out)
        unreadable.update(record_id for record_id, facts in loaded.items() if facts.read_failed)
        usable.update(record_id for record_id, facts in loaded.items() if facts.recognised and not facts.read_failed)
        for facts in loaded.values():
            for edges in facts.pending_edges.values():
                specifiers.update(fact.get("toName") or "" for fact in edges
                                  if fact.get("relation") == RecordRelations.IMPORTS_FROM.value)
    if not unreadable:
        return specifiers, frozenset(), frozenset()
    # A vote missing a file it could not read can pin another module path: no Go file is resolved against it this build.
    logger.warning("%d Go file(s) unreadable for the module vote; keeping the edges of all %d Go file(s)",
                   len(unreadable), len(go_records))
    # Exempt from the abort threshold only files whose facts were usable: absent or unrecognised ones count as they always did.
    return specifiers, frozenset(go_records), frozenset(usable)


async def take_repo_globals(index: SymbolIndex, imports: ImportResolution, org_id: str,
                            facts_source: CodeFactsSource | None) -> RepoGlobals:
    """Vote once, over the whole repo's imports, using ``imports`` (which knows the repo's go.mod folders and Go
    packages) to count them. Facts are streamed in batches, never held together."""
    if not imports.has_go():
        return RepoGlobals()
    specifiers, held, exempt = await _go_specifiers(index, org_id, facts_source)
    imports.learn_go_modules(specifiers)
    return RepoGlobals(go_modules=imports.go_modules, held=held, exempt=exempt)
