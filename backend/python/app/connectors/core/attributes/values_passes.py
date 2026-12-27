"""The values passes after a sync: chunks 2 to ``MAX_VALUE_PASSES`` of a connector's fields.

Chunk 1 rides the sync's own list request. The later chunks are read here, over the records the sync wrote chunk 1
for, after the sync's own writes, so a record's first values never wait for them:

- each chunk is one ``values_pass.run_chunk_pass``; chunks run one after another, so a pass holds one page in memory;
- source calls are counted against ``MAX_VALUE_PASS_CALLS``; a pass that would go past it stops unfinished;
- a stop or a lost lease cancels the sync's task, and with it the passes: ``CancelledError`` is never caught here;
- a failed source call or write is logged once, with ids only, and ends this run's passes; the next sync reads again,
  and a record already written is skipped by ``merge_chunk``'s older-read rule;
- a chunk's keys become ``indexed`` only when its pass finished over the records of a complete sync (one that read
  every record), and only the keys that pass asked the source for. A pass that did not finish promotes nothing, so an
  outage is never read as "no values".
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeDefinition
from app.modules.attributes.values_pass import (
    MAX_VALUE_PASSES,
    ChunkRead,
    run_chunk_pass,
)
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

#: One source call: the page's reads and the next cursor (``None`` after the last page).
FetchPage = Callable[[str | None], Awaitable[tuple[Sequence[ChunkRead], str | None]]]
#: The pages of one chunk, given the chunk and the definitions it reads.
PageFetcher = Callable[[int, Sequence[AttributeDefinition]], FetchPage]

logger = logging.getLogger(__name__)

#: Source calls one sync's passes may make, every chunk together: a pass over a million records at 100 a page is
#: 10,000 calls a chunk, and at most three chunks follow the first.
MAX_VALUE_PASS_CALLS = 10_000 * (MAX_VALUE_PASSES - 1)


class PassBudgetSpent(RuntimeError):
    """The passes reached ``MAX_VALUE_PASS_CALLS``: the chunk being read is unfinished."""


@dataclass
class PassesOutcome:
    """What one run of the passes did. ``unfinished``: the chunk that failed or ran out of budget, if any."""

    finished: list[int] = field(default_factory=list)
    unfinished: int | None = None
    api_calls: int = 0
    promoted: int = 0


def later_chunks(definitions: Iterable[AttributeDefinition]) -> dict[int, list[AttributeDefinition]]:
    """The definitions of each stored chunk past the first, in chunk order. A key with no stored chunk is not read."""
    out: dict[int, list[AttributeDefinition]] = {}
    for d in definitions:
        if 1 < d.values_chunk <= MAX_VALUE_PASSES:
            out.setdefault(d.values_chunk, []).append(d)
    return dict(sorted(out.items()))


async def run_values_passes(
    graph: IGraphDBProvider,
    config: ConfigurationService,
    org_id: str,
    connector_id: str,
    definitions: Iterable[AttributeDefinition],
    fetcher: PageFetcher,
    *,
    complete: bool,
    log: logging.Logger,
    max_calls: int = MAX_VALUE_PASS_CALLS,
) -> PassesOutcome:
    """Read every later chunk of ``definitions`` through ``fetcher`` and write its values; then, when ``complete`` says
    the pages cover every record of the connector, mark the keys of each finished chunk ``indexed``."""
    chunks = later_chunks(definitions)
    outcome = PassesOutcome()
    if not chunks:
        return outcome
    started = time.monotonic()
    log_event(logger, "values_pass.run.start", connector_id=connector_id, chunks=len(chunks),
              keys=sum(len(v) for v in chunks.values()), complete=complete)
    for chunk, defs in chunks.items():
        fetch = fetcher(chunk, defs)

        async def counted(cursor: str | None, fetch: FetchPage = fetch) -> tuple[Sequence[ChunkRead], str | None]:
            if outcome.api_calls >= max_calls:
                raise PassBudgetSpent
            outcome.api_calls += 1
            return await fetch(cursor)

        try:
            await run_chunk_pass(graph, chunk, [d.key for d in defs], counted, connector_id=connector_id)
        except PassBudgetSpent:
            log_event(logger, "values_pass.budget_spent", level=logging.WARNING, connector_id=connector_id,
                      chunk=chunk, api_calls=outcome.api_calls)
            outcome.unfinished = chunk
            break
        except Exception as e:
            error_class.log_failure(log, "values_pass.failed", e, include_error_text=False, connector_id=connector_id,
                                    chunk=chunk, api_calls=outcome.api_calls)
            outcome.unfinished = chunk
            break
        outcome.finished.append(chunk)
    if complete and outcome.finished:
        read = {d.key for chunk in outcome.finished for d in chunks[chunk]}
        await _promote(config, org_id, connector_id, read, outcome, log)
    log_event(logger, "values_pass.run.end", connector_id=connector_id, finished=len(outcome.finished),
              unfinished=outcome.unfinished, api_calls=outcome.api_calls, promoted=outcome.promoted,
              ms=int((time.monotonic() - started) * 1000))
    return outcome


async def _promote(config: ConfigurationService, org_id: str, connector_id: str, read: set[str],
                   outcome: PassesOutcome, log: logging.Logger) -> None:
    """``building`` → ``indexed`` for the keys a finished pass read; any other state (``volatile``, ``not_fetched``, a
    key the definitions pass dropped meanwhile) is left as it is."""

    def mutate(current: dict[str, str]) -> dict[str, str]:
        out = dict(current)
        lifted = [key for key in read if out.get(key) == BUILDING]
        out.update(dict.fromkeys(lifted, INDEXED))
        # Run again on a lost compare-and-set round: the count is of the round that was stored.
        outcome.promoted = len(lifted)
        return out

    try:
        await CoverageStore(config).update(org_id, connector_id, mutate)
    except Exception as e:
        outcome.promoted = 0
        error_class.log_failure(log, "values_pass.coverage_failed", e, include_error_text=False,
                                connector_id=connector_id, keys=len(read))
