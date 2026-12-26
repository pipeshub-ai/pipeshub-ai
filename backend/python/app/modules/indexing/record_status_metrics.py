"""The refresh of ``pipeshub_records_by_indexing_status``: the graph's records counted by indexing status, announced as
``records.indexing_status.counted`` for the ops exporter.

Started only when something listens to that event (the exporter, when it is on), and only the reporting worker counts
(``should_run``): every uvicorn worker runs the lifespan, and one count per worker would multiply the reads and mix counts of
different ages under the exporter's ``max``.
Refreshes run one after another; the next starts ``max(MIN_INTERVAL_S, DUTY x the last one's duration)`` later, so the count
takes at most 1% of the store's time however large the graph grows. The store is asked to stop a count past ``TIMEOUT_S`` and
the loop stops waiting for it then. A success is served until it is ``STALE_INTERVALS`` times the interval in force at that
success old, checked when the exporter reads it, so a count still running past that deadline does not keep it served; a failed
count drops it at once when the next count would start after that deadline. A count that old is never served as the current
one, and ``absent()`` alerts on the gap (a last-success timestamp series would need its own alert rule to mean anything).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, NoReturn

from app import platform_events
from app.config.constants.arangodb import ProgressStatus
from app.core.org_context import system
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIN_INTERVAL_S = 60.0
DUTY = 100
TIMEOUT_S = 60.0
STALE_INTERVALS = 3
_STATUSES = tuple(sorted(s.value for s in ProgressStatus))
COUNTED = "records.indexing_status.counted"


def fold_statuses(counts: Mapping[str, int]) -> dict[str, int]:
    """Every known status (zeros too) plus ``unknown``, which also takes any status outside ``ProgressStatus``: the series
    always sums to the store's record count and its label set stays closed."""
    folded = dict.fromkeys((*_STATUSES, "unknown"), 0)
    for status, n in counts.items():
        folded[status if status in folded else "unknown"] += n
    return folded


async def refresh_record_status(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    should_run: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> NoReturn:
    fresh_until: float | None = None  # past this, the counts served are too old to keep
    while True:
        interval = MIN_INTERVAL_S
        if should_run():
            started = clock()
            try:
                # Every org's records: PostgreSQL counts org by org only under a system context.
                with system("record_status_metrics"):
                    counts = fold_statuses(await asyncio.wait_for(
                        graph_provider.count_records_by_indexing_status(timeout=TIMEOUT_S), TIMEOUT_S))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                now = clock()
                interval = max(MIN_INTERVAL_S, DUTY * (now - started))
                # Dropped now if the next count would start past it: the count is never served once that old.
                dropped = fresh_until is not None and now + interval > fresh_until
                if dropped:
                    platform_events.emit("records.indexing_status.counted", records_by_status=None, fresh_until=None)
                    fresh_until = None
                error_class.log_failure(logger, "indexing.status_counts.failed", e, level=logging.WARNING,
                                        include_error_text=False, series_dropped=dropped)
            else:
                now = clock()
                interval = max(MIN_INTERVAL_S, DUTY * (now - started))
                fresh_until = now + STALE_INTERVALS * interval
                # The deadline also holds while a later count is still running: the exporter stops serving at it.
                platform_events.emit("records.indexing_status.counted", records_by_status=counts, fresh_until=fresh_until)
                log_event(logger, "indexing.status_counts", duration_ms=round((now - started) * 1000),
                          **{status.lower(): n for status, n in counts.items()})
        _ = await sleep(interval)
