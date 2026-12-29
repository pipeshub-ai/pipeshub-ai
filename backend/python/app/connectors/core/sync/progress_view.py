"""What a connector is doing, in one answer for the connector card and panel.

Two stages, read from two places:

- reading from the source: the running sync's snapshot and the run history,
  both on the app doc (``sync_progress``);
- making searchable: counted from record state, never from events, so a
  redelivered message cannot be counted twice.

``detail="summary"`` is what a card polls: the app doc plus a count of the
records not yet settled, one index seek. ``detail="full"`` adds the
connector's stats with the reasons records are not searchable, which walks the
connector and so is cached briefly. The run history is small and on the doc,
so both levels carry it.

A custom source also gets ``recordCounts``: what was pushed need not sit under
a record group, and the stats walk record groups only, so its records are
counted by connector id. Its one count then asks every status, so it reads all
of the source's records, not only the unsettled ones; the answer is cached as
for any connector.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AppStatus, CollectionNames, ProgressStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_progress import parse_json_field, parse_run_history
from app.connectors.sources.custom_source.model import is_custom_source
from app.services.messaging.work_hold import work_held
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# No record written, checkpoint saved or phase entered for this long, and not
# waiting on a rate limit: the run is shown as making no progress.
STALL_AFTER_MS = 20 * 60 * 1000
# Indexing speed is the records the pipeline finished with in this window,
# searchable or not (``INDEXING_SETTLED_STATUSES``). A record set aside before
# the pipeline carries no finish time and is not in it, so the estimate reads
# long on a source with many of those. An estimate is given only once at least
# this many finished in the window: fewer is noise.
RATE_WINDOW_MS = 10 * 60 * 1000
MIN_RATE_SAMPLE = 20
# The speed is measured from the first record finished in the window, and only
# once those records span this long. Over the whole window it reads up to ten
# times too slow in the minutes after indexing starts (an estimate of an hour
# for seven minutes of work); over a few seconds one burst reads as the speed.
MIN_RATE_SPAN_MS = 60 * 1000

_WAITING = (ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value, ProgressStatus.PAUSED.value)
_UNSETTLED = (*_WAITING, ProgressStatus.IN_PROGRESS.value, ProgressStatus.FAILED.value)
_EVERY_STATUS = tuple(status.value for status in ProgressStatus)
_SYNCING = (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value)

# How long the progress answer waits to hear whether indexing is on hold.
_ON_HOLD_TIMEOUT_S = 1.5
_CACHE_TTL_S = 10.0
_CACHE_MAX = 2000
_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_locks: dict[tuple[str, str], asyncio.Lock] = {}


async def _cached(key: tuple[str, str], load):  # noqa: ANN001, ANN202
    """One load per key per TTL however many viewers poll; the cache is per process."""
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        value = await load()
        if len(_cache) >= _CACHE_MAX:
            now = time.monotonic()
            for stale in [k for k, (exp, _) in _cache.items() if exp <= now]:
                _cache.pop(stale, None)
                _locks.pop(stale, None)
            if len(_cache) >= _CACHE_MAX:
                _cache.clear()
                # Keep only locks someone holds; a dropped one is just made again.
                for idle in [k for k, held in _locks.items() if not held.locked()]:
                    del _locks[idle]
        _cache[key] = (time.monotonic() + _CACHE_TTL_S, value)
        return value


def _live_run(doc: dict[str, Any], now: int) -> dict[str, Any] | None:
    """The running sync's snapshot, only while the connector says it is syncing.

    A snapshot left on an idle doc (a write that raced the run's end) is not shown.
    """
    if doc.get("status") not in _SYNCING:
        return None
    run = parse_json_field(doc.get(ConnectorStateKeys.SYNC_PROGRESS))
    if not run:
        return None
    throttled_until = run.get("throttledUntil")
    if not (isinstance(throttled_until, (int, float)) and throttled_until > now):
        throttled_until = None
    last_activity = int(run.get("lastActivityAt") or run.get("startedAt") or now)
    waited_until = run.get("throttledUntil")
    if isinstance(waited_until, (int, float)):
        # A pause the source asked for is not a stall, nor are the first minutes after it ends.
        last_activity = max(last_activity, int(waited_until))
    return {
        **run,
        "throttledUntil": throttled_until,
        "stalled": throttled_until is None and now - last_activity > STALL_AFTER_MS,
    }


_BEING_INDEXED = (*_WAITING, ProgressStatus.IN_PROGRESS.value)


def indexing_groups(by_status: dict[str, int]) -> dict[str, int]:
    """Records per indexing status, as a custom source's page and its ``GET /ingest`` give them. A status in none of
    these (nothing to index, or indexing is off for the record) counts in a total only."""
    return {
        "indexed": by_status.get(ProgressStatus.COMPLETED.value, 0),
        "indexing": sum(by_status.get(status, 0) for status in _BEING_INDEXED),
        "failed": by_status.get(ProgressStatus.FAILED.value, 0),
    }


def _indexing_summary(
    counts: dict[str, int], indexed_recently: int, span_ms: int = RATE_WINDOW_MS,
) -> dict[str, Any]:
    """``span_ms``: how long ago the first of the ``indexed_recently`` records finished."""
    waiting = sum(counts.get(s, 0) for s in _WAITING)
    in_progress = counts.get(ProgressStatus.IN_PROGRESS.value, 0)
    backlog = waiting + in_progress
    span_ms = min(max(span_ms, 0), RATE_WINDOW_MS)
    per_minute = indexed_recently / (max(span_ms, MIN_RATE_SPAN_MS) / 60000)
    eta_seconds = (
        int(backlog / per_minute * 60)
        if backlog and indexed_recently >= MIN_RATE_SAMPLE and span_ms >= MIN_RATE_SPAN_MS
        else None
    )
    return {
        "waiting": waiting,
        "inProgress": in_progress,
        "failed": counts.get(ProgressStatus.FAILED.value, 0),
        "indexedRecently": indexed_recently,
        "perMinute": round(per_minute, 1),
        "etaSeconds": eta_seconds,
        # Work is queued and none of it was seen moving. Why is not known here: other work may be ahead of it, or
        # indexing may be stopped, so the wording must not name a cause.
        "waitingInLine": backlog > 0 and in_progress == 0 and indexed_recently == 0,
    }


async def _on_hold(org_id: str, connector_id: str) -> bool:
    """A plug-in that cannot say, or does not in time, leaves the rest of the progress answer standing."""
    try:
        return await asyncio.wait_for(work_held(org_id, connector_id, models=True), _ON_HOLD_TIMEOUT_S)
    except Exception as exc:
        log_failure(
            logger, "Could not ask whether indexing is on hold", exc,
            level=logging.WARNING, include_error_text=False, connector_id=connector_id,
        )
        return False


async def build_progress_view(
    graph_provider: IGraphDBProvider,
    org_id: str,
    connector_id: str,
    *,
    detail: str = "summary",
) -> dict[str, Any] | None:
    """The progress answer for one connector, or None when it does not exist."""
    doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value)
    if not doc:
        return None
    now = get_epoch_timestamp_in_ms()
    since = now - RATE_WINDOW_MS
    custom_source = is_custom_source(doc)

    async def load_indexing() -> tuple[dict[str, Any], dict[str, int]]:
        asked = _EVERY_STATUS if custom_source else _UNSETTLED
        counts = await graph_provider.count_connector_records_by_status(connector_id, list(asked))
        indexed_recently, first_finish = await graph_provider.count_records_indexed_since(connector_id, since)
        span = now - first_finish if first_finish is not None else RATE_WINDOW_MS
        return _indexing_summary(counts, indexed_recently, span), counts

    runs = parse_run_history(doc.get(ConnectorStateKeys.SYNC_RUNS))
    # Part of the cache key: a count from before a run's last items must not say "up to date" once it has ended.
    settled = f"{connector_id}:{runs[0].get('finishedAt') if runs else None}"
    indexing, counts = await _cached(("summary", settled), load_indexing)
    view: dict[str, Any] = {
        "connectorId": connector_id,
        "status": doc.get("status") or AppStatus.IDLE.value,
        "isActive": bool(doc.get("isActive")),
        "run": _live_run(doc, now),
        "lastRun": runs[0] if runs else None,
        "recentRuns": runs,
        "lastError": parse_json_field(doc.get(ConnectorStateKeys.LAST_SYNC_ERROR)),
        "awaitingFirstSync": bool(doc.get(ConnectorStateKeys.AWAITING_FIRST_SYNC)),
        "readyAt": doc.get(ConnectorStateKeys.READY_AT),
        # Not cached with the counts: whoever lifts a hold looks here at once.
        "indexing": {**indexing, "onHold": await _on_hold(org_id, connector_id)},
        # Only asked when there is no history: on an upgraded install, content synced
        # before history was kept must not read as "not synced yet".
        "hasSearchableContent": True if runs else await _cached(
            ("content", connector_id), lambda: graph_provider.has_records_indexed_since(connector_id, 0)
        ),
    }
    if custom_source:
        view["recordCounts"] = {"total": sum(counts.values()), **indexing_groups(counts), "indexingStatus": counts}
    if detail == "full":

        async def load_stats() -> dict[str, Any] | None:
            result = await graph_provider.get_connector_stats(org_id, connector_id)
            return result.get("data") if result.get("success") else None

        view["stats"] = await _cached(("stats", settled), load_stats)
    return view
