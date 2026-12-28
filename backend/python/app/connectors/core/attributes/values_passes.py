"""The values passes after a sync: chunks 2 to ``MAX_VALUE_PASSES`` of a connector's fields.

Chunk 1 rides the sync's own list request. The later chunks are read here, over the records the sync wrote chunk 1
for, after the sync's own writes, so a record's first values never wait for them:

- each chunk is one ``values_pass.run_chunk_pass``; chunks run one after another, so a pass holds one page in memory;
- source calls are charged to a ``PassBudget`` of ``MAX_VALUE_PASS_POINTS``, at what the source bills for them (Jira:
  one point a call and one an issue returned); a call that could go past it is not made and the pass stops unfinished;
- a page that could not read some of its records still returns the others to be written and leaves the chunk
  unfinished (``PassBudget.leave_unread``);
- the source can stop the passes (``PassStopped``): its quota is running low, or it throttled a call. A stopped pass is
  unfinished and is never retried here, so background reads never spend the quota the sync itself needs;
- a stop or a lost lease cancels the sync's task, and with it the passes: ``CancelledError`` is never caught here;
- a failed source call or write is logged once, with ids only, and ends this run's passes. Nothing retries it across
  syncs: a later sync reads the chunk again only for the records it writes chunk 1 for (those that changed, or every
  one on a full sync), and a record already written is skipped by ``merge_chunk``'s older-read rule;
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

logger = logging.getLogger(__name__)

#: Rate-limit points one sync's passes may spend, every chunk together. Jira Cloud's global app pool is 65,000 points
#: an hour for every tenant of the app together, and a quota 429 denies every call, the sync's own included, until the
#: hour resets (https://developer.atlassian.com/cloud/jira/platform/rate-limiting/). A page of 100 issues costs about
#: 101 points, so this is about 64 pages, a tenth of the pool. A connector with more records than this reaches stays
#: ``building`` for its later chunks rather than risk the sync.
MAX_VALUE_PASS_POINTS = 6_500


class PassBudgetSpent(RuntimeError):
    """The next call could go past the passes' budget: the chunk being read is unfinished."""


class PassStopped(RuntimeError):
    """The source asked the passes to stop (``signal``: ``quota_low``, ``quota``, ``throttled``): the chunk is unfinished,
    and no call is retried, so the quota left is the sync's."""

    def __init__(self, signal: str) -> None:
        super().__init__(signal)
        self.signal = signal


class PassBudget:
    """The points the passes may still spend, charged as the source bills them, and whether the source asked to
    stop. A fetcher calls ``before_call`` with the most a call can cost, then ``charge`` with what it cost."""

    def __init__(self, points: int) -> None:
        self.points = points
        self.spent = 0
        self.calls = 0
        self._stop: str | None = None
        self._spent_out = False
        self._unread = 0

    def before_call(self, most: int) -> None:
        if self._stop is not None:
            raise PassStopped(self._stop)
        if self.spent + most > self.points:
            self._spent_out = True
            raise PassBudgetSpent

    def charge(self, points: int) -> None:
        self.calls += 1
        self.spent += points

    def stop(self, signal: str) -> None:
        """Make no call after this one: the page in hand is still written."""
        self._stop = signal

    @property
    def stopped(self) -> str | None:
        """The signal the source stopped the passes with, if it did."""
        return self._stop

    @property
    def spent_out(self) -> bool:
        """Whether a call was refused for the budget, even one a fetcher caught to return the reads it had."""
        return self._spent_out

    def leave_unread(self, records: int) -> None:
        """A page returned its other reads to be written but could not read ``records`` of its records: the chunk
        being read cannot finish."""
        self._unread += records

    @property
    def unread(self) -> int:
        return self._unread


#: The pages of one chunk, given the chunk, the definitions it reads and the budget its calls are charged to.
PageFetcher = Callable[[int, Sequence[AttributeDefinition], PassBudget], FetchPage]


@dataclass
class PassesOutcome:
    """What one run of the passes did. ``unfinished``: the chunk that failed, was stopped or ran out of budget, if any;
    ``stopped``: why the source stopped it."""

    finished: list[int] = field(default_factory=list)
    unfinished: int | None = None
    stopped: str | None = None
    api_calls: int = 0
    points: int = 0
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
    max_points: int = MAX_VALUE_PASS_POINTS,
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
    budget = PassBudget(max_points)
    for chunk, defs in chunks.items():
        unread_before = budget.unread
        try:
            await run_chunk_pass(graph, chunk, [d.key for d in defs], fetcher(chunk, defs, budget),
                                 connector_id=connector_id)
            # A stop or a refused call on the chunk's last page: no call followed to raise it.
            if budget.stopped is not None:
                raise PassStopped(budget.stopped)
            if budget.spent_out:
                raise PassBudgetSpent
        except PassBudgetSpent:
            log_event(logger, "values_pass.budget_spent", level=logging.WARNING, connector_id=connector_id,
                      chunk=chunk, api_calls=budget.calls, points=budget.spent)
            outcome.unfinished = chunk
            break
        except PassStopped as e:
            log_event(logger, "values_pass.stopped", level=logging.WARNING, connector_id=connector_id, chunk=chunk,
                      signal=e.signal, api_calls=budget.calls, points=budget.spent)
            outcome.unfinished, outcome.stopped = chunk, e.signal
            break
        except Exception as e:
            error_class.log_failure(log, "values_pass.failed", e, include_error_text=False, connector_id=connector_id,
                                    chunk=chunk, api_calls=budget.calls)
            outcome.unfinished = chunk
            break
        finally:
            outcome.api_calls, outcome.points = budget.calls, budget.spent
        if budget.unread > unread_before:
            # Every page was written, but some records could not be read: the chunk's keys stay building.
            log_event(logger, "values_pass.unread", level=logging.WARNING, connector_id=connector_id, chunk=chunk,
                      records=budget.unread - unread_before)
            outcome.unfinished = outcome.unfinished or chunk
            continue
        outcome.finished.append(chunk)
    if complete and outcome.finished:
        read = {d.key for chunk in outcome.finished for d in chunks[chunk]}
        await _promote(config, org_id, connector_id, read, outcome, log)
    log_event(logger, "values_pass.run.end", connector_id=connector_id, finished=len(outcome.finished),
              unfinished=outcome.unfinished, api_calls=outcome.api_calls, points=outcome.points,
              promoted=outcome.promoted,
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
