"""After every sync of a connector that reads version times: read the ones its records still owe.

Order: the records someone asked for since the last run (the demand lane), then the most recently changed first. Reads
spend an hourly budget per source credential (``CONNECTOR_VERSION_TIME_READS_PER_HOUR``, raised to drain what is owed
within ``CONNECTOR_VERSION_TIME_TARGET_DAYS``), shared by every instance on that credential; the first throttle stops
that credential until the next hour. An outcome is written only while the record still holds the revision that was
read. Records that owe a read without a marker (from before version times, moved by an older image, restored from the
trash) are given one by a rolling scan that resumes from a cursor on the connector's app document. Nothing here fails the sync: a failure is logged and the work is left for the next run.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import time
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.version_time import (
    READ_TIMEOUT_S,
    VersionRead,
    _redis,
    add_to_lane,
    demand_key,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.models.source_dates import (
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    VersionTimeState,
    epoch_ms,
    version_time_state,
)
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

READS_PER_HOUR_ENV = "CONNECTOR_VERSION_TIME_READS_PER_HOUR"
TARGET_DAYS_ENV = "CONNECTOR_VERSION_TIME_TARGET_DAYS"
DEFAULT_READS_PER_HOUR = 5_000
# The most the drain target may raise a credential's hourly reads to when its connector states no ceiling of its own.
DEFAULT_MAX_READS_PER_HOUR = 20_000
# A run reads for at most this long, then leaves the rest for the next run: the sync's task and lease are never held.
RUN_TIME_LIMIT_S = 600.0
DEFAULT_TARGET_DAYS = 14
MARK_PAGE_SIZE = 1_000
# Records the rolling scan reads in a run (it writes a marker only where one is owed): a sync is never held by a large connector.
MARK_RECORDS_PER_RUN = 50_000
SEEK_PAGE_SIZE = 200
_HOUR_MS = 3_600_000
_BUDGET_TTL_S = 3 * 3600
_KEY_PREFIX = "pipeshub:versiontime"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return max(0, int(raw)) if raw else default
    except ValueError:
        return default


def reads_per_hour(pending: int, ceiling: int | None = None) -> int:
    """The hourly reads a credential may make: the configured rate (0 turns reads off), raised to drain ``pending`` within
    the target, and capped by the connector's own ceiling (a share of the source's quota) when it states one, else by
    DEFAULT_MAX_READS_PER_HOUR (or the configured rate, when that is higher)."""
    base = _env_int(READS_PER_HOUR_ENV, DEFAULT_READS_PER_HOUR)
    if base == 0:
        return 0
    days = _env_int(TARGET_DAYS_ENV, DEFAULT_TARGET_DAYS) or DEFAULT_TARGET_DAYS
    rate = max(base, math.ceil(pending / (days * 24))) if pending else base
    if isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling >= 0:
        return min(rate, ceiling)
    return min(rate, max(base, DEFAULT_MAX_READS_PER_HOUR))


class _Budget:
    """An hourly counter per credential in Redis, and a stop for the rest of the hour after a throttle. The hour is the
    current one at each call: a run that crosses an hour spends the new hour's counter, as an instance started then does."""

    def __init__(self, redis: Any, credential: str, now_ms: int, namespace: str = "") -> None:  # noqa: ANN401
        # Hashed: the key names an account, and Redis keys show up in monitoring.
        cred = hashlib.sha256(credential.encode()).hexdigest()[:32]
        prefix = f"{namespace}:{_KEY_PREFIX}" if namespace else _KEY_PREFIX
        self.redis = redis
        self._reads = f"{prefix}:reads:{cred}"
        self._stop = f"{prefix}:stop:{cred}"
        self._now_ms, self._started = now_ms, time.monotonic()

    def _hour(self) -> int:
        return (self._now_ms + int((time.monotonic() - self._started) * 1000)) // _HOUR_MS

    @property
    def count_key(self) -> str:
        return f"{self._reads}:{self._hour()}"

    @property
    def stop_key(self) -> str:
        return f"{self._stop}:{self._hour()}"

    async def stopped(self) -> bool:
        return bool(await self.redis.exists(self.stop_key))

    async def stop(self) -> None:
        await self.redis.set(self.stop_key, "1", ex=_BUDGET_TTL_S)

    async def take(self, limit: int) -> str | None:
        """The counter a read was taken from, or None when the hour's budget is spent."""
        key = self.count_key
        used = int(await self.redis.incr(key))
        if used == 1:
            await self.redis.expire(key, _BUDGET_TTL_S)
        if used > limit:
            await self.redis.decr(key)
            return None
        return key

    async def give_back(self, key: str) -> None:
        await self.redis.decr(key)

    async def observed(self) -> int:
        """Reads per hour as last seen: the previous full hour, else this one so far."""
        last = await self.redis.get(f"{self._reads}:{self._hour() - 1}")
        return int(last) if last else int(await self.redis.get(self.count_key) or 0)


async def _mark_old_records(graph: IGraphDBProvider, connector_id: str, app: dict[str, Any], halted: Callable[[], bool]) -> None:
    """Give a marker to every record that owes a read and carries none, ordered by its source time: records written before
    version times, records whose revision an older image moved without touching the pair, and records restored from the
    trash (which lost their marker there). A rolling scan by key: at most MARK_RECORDS_PER_RUN records a run, resumed from a
    cursor on the app document, starting over after the last record, so drift is found within a bounded number of runs."""
    after = app.get(ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY)
    done = 0
    while done < MARK_RECORDS_PER_RUN and not halted():
        page = await graph.page_records_for_version_time(connector_id, after, MARK_PAGE_SIZE)
        if not page:
            # One pass ends: the first one makes the connector able to read as drained; the next run starts over.
            updates = {ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY: None, ConnectorStateKeys.VERSION_TIME_MARK_DONE: True}
            await graph.update_node(connector_id, CollectionNames.APPS.value, updates)
            app.update(updates)
            return
        handled = after
        for doc in page:
            if halted():
                break
            if (
                not doc.get("isDeleted")
                and doc.get("externalRevisionId")  # no revision, no read to bind: never marked
                and doc.get(SOURCE_VERSION_PENDING_FIELD) is None
                and version_time_state(doc) is VersionTimeState.PENDING
            ):
                at = epoch_ms(doc.get("sourceLastModifiedTimestamp")) or epoch_ms(doc.get("createdAtTimestamp")) or 1
                await graph.update_node_fields_if_match(
                    doc["_key"], CollectionNames.RECORDS.value, {SOURCE_VERSION_PENDING_FIELD: at},
                    {"externalRevisionId": doc.get("externalRevisionId"), SOURCE_VERSION_PENDING_FIELD: None},
                )
            handled = doc["_key"]
        done += len(page)
        if handled != after:
            # Resumed after the last record handled: a stop inside a page leaves the rest of it to the next run.
            after = handled
            await graph.update_node(connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY: after})


async def _read_one(
    connector: Any, graph: IGraphDBProvider, doc: dict[str, Any], time_left: float,  # noqa: ANN401
) -> tuple[VersionRead, bool]:
    """The read, and whether its outcome was stored. A write refused because the record moved on since it was read leaves the
    record owed: it is not settled, so it keeps its place in the demand lane. ``time_left``: what is left of the run, which
    bounds the read too, so a read started just before RUN_TIME_LIMIT_S does not hold the sync past it."""
    try:
        # Bounded here too: a reader that does more than the wrapped call (or skips the wrapper) holds no run.
        read = await asyncio.wait_for(connector.read_version_time(doc), max(0.0, min(READ_TIMEOUT_S * 2, time_left)))
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        if time_left >= READ_TIMEOUT_S * 2:
            log_event(logger, "version_time.reader_raised", level=logging.WARNING, error_class="TimeoutError")
        # Cut at the end of the run: the record stays owed, and in the lane, for the next run.
        return VersionRead(VersionTimeState.PENDING), False
    except Exception as error:   # a reader is meant to answer through read_version_time; one that raises owes a read
        log_event(logger, "version_time.reader_raised", level=logging.WARNING, error_class=type(error).__name__)
        return VersionRead(VersionTimeState.PENDING), False
    if read.state is VersionTimeState.PENDING:
        return read, False
    # Bound to the revision read: a record whose content moved since keeps its marker for the next run.
    written = await graph.update_node_fields_if_match(
        doc["_key"], CollectionNames.RECORDS.value,
        {SOURCE_VERSION_TIME_FIELD: read.at_ms if read.state is VersionTimeState.TIME else None,
         SOURCE_VERSION_REVISION_FIELD: doc.get("externalRevisionId")},
        {"externalRevisionId": doc.get("externalRevisionId"), SOURCE_VERSION_PENDING_FIELD: doc.get(SOURCE_VERSION_PENDING_FIELD)},
        unset=(SOURCE_VERSION_PENDING_FIELD,) + (() if read.state is VersionTimeState.TIME else (SOURCE_VERSION_TIME_FIELD,)),
    )
    return read, bool(written)


async def _owed_demand(
    graph: IGraphDBProvider, connector_id: str, taken: set[str], halted: Callable[[], bool],
) -> list[dict[str, Any]]:
    """The owed records among ``taken`` (the ids taken from the lane), fetched until a stop. An id fetched and not owed (another
    connector's, deleted, no marker) leaves ``taken``; every other id stays in it, the ones a stop or a failure left unfetched too."""
    docs = []
    for key in sorted(taken):
        if halted():
            break
        doc = await graph.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True)
        if (
            doc and doc.get("connectorId") == connector_id and not doc.get("isDeleted")
            and doc.get(SOURCE_VERSION_PENDING_FIELD) is not None
        ):
            # Under the key it was asked for: a provider's get_document may answer it as ``id`` (ArangoDB does).
            docs.append({**doc, "_key": key})
        else:
            taken.discard(key)
    return docs


async def _restore_demand(redis: Any, lane: str, keys: set[str]) -> None:  # noqa: ANN401
    """Ids taken from the lane and not finished go back, so they keep their place for the next run. Never raises."""
    if not keys:
        return
    try:
        await add_to_lane(redis, lane, sorted(keys))
    except Exception as error:
        log_event(logger, "version_time.demand_not_restored", level=logging.DEBUG, error_class=type(error).__name__)


async def run_version_times(
    connector: Any,  # noqa: ANN401
    connector_id: str,
    graph: IGraphDBProvider,
    *,
    redis: Any = None,  # noqa: ANN401
    namespace: str = "",
    now_ms: int | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """One run for ``connector``: returns what the sync summary shows (``pending``, ``readsLastHour``, ``etaMs``: the time left, in ms),
    or None for a connector that reads no version times or a run that could not finish.

    ``should_stop``: asked before every read (the sync's lease is lost, the sync was stopped); when true the run ends there,
    so two runners never read for one connector at once. A run also ends after RUN_TIME_LIMIT_S."""
    # Asked of the class: a connector reads version times only by defining both methods.
    if not (callable(getattr(type(connector), "version_time_budget_key", None)) and callable(getattr(type(connector), "read_version_time", None))):
        return None
    keyf = connector.version_time_budget_key
    try:
        credential = keyf()
        if not credential:
            return None
        client, namespace = (redis, namespace) if redis is not None else _redis()
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        budget = _Budget(client, str(credential), now, namespace)
        deadline = time.monotonic() + RUN_TIME_LIMIT_S

        def halted() -> bool:
            return time.monotonic() > deadline or bool(should_stop and should_stop())

        app = await graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
        await _mark_old_records(graph, connector_id, app, halted)
        pending = await graph.count_version_time_pending(connector_id)
        limit = reads_per_hour(pending, getattr(connector, "version_time_reads_per_hour_ceiling", None))
        reads = 0
        if limit > 0 and not halted() and not await budget.stopped():
            # A record read once in a run is not read again in it, whatever the outcome.
            attempted: set[str] = set()
            lane = demand_key(connector_id, namespace)
            # Ids taken from the lane that no read has settled yet: they go back when the run ends, however it ends (a fetch
            # that fails or is cancelled included), so the records keep their place for the next run.
            lane_left: set[str] = set()
            try:
                lane_left.update(await client.spop(lane, limit) or [])
                demand = await _owed_demand(graph, connector_id, lane_left, halted)
                before: tuple[int, str] | None = None
                while True:
                    page = demand or await graph.get_version_time_pending_page(connector_id, SEEK_PAGE_SIZE, before)
                    if not page:
                        break
                    outcome: bool | None = False
                    for doc in page:
                        if doc["_key"] in attempted:
                            continue
                        attempted.add(doc["_key"])
                        if halted():
                            outcome = None
                            break
                        if doc.get("isDeleted") or not doc.get("externalRevisionId"):
                            # In the trash, or with no revision a read could be bound to: nothing to read; the marker goes, so the
                            # connector can read as drained. A record that later gets a revision is marked again when written.
                            # Only as the page saw it: a record restored from the trash keeps its marker (the restore leaves it), and one
                            # given a revision since owes the read the marker stands for.
                            seen = {SOURCE_VERSION_PENDING_FIELD: doc.get(SOURCE_VERSION_PENDING_FIELD), "externalRevisionId": doc.get("externalRevisionId")}
                            if doc.get("isDeleted"):
                                seen["isDeleted"] = True
                            if await graph.update_node_fields_if_match(
                                doc["_key"], CollectionNames.RECORDS.value, {SOURCE_VERSION_PENDING_FIELD: None}, seen,
                                unset=(SOURCE_VERSION_PENDING_FIELD,),
                            ):
                                lane_left.discard(doc["_key"])
                            continue
                        outcome, finished = await _spend(connector, graph, budget, limit, doc, halted, deadline)
                        if outcome is None:
                            break
                        reads += 1
                        if finished:
                            lane_left.discard(doc["_key"])
                        if outcome:
                            break
                    if outcome is None or outcome:
                        break
                    if not demand:
                        last = page[-1]
                        before = (last[SOURCE_VERSION_PENDING_FIELD], last["_key"])
                    demand = []
            finally:
                await _restore_demand(client, lane, lane_left)
        pending = await graph.count_version_time_pending(connector_id)
        if pending == 0 and app.get(ConnectorStateKeys.VERSION_TIME_MARK_DONE) and not app.get(ConnectorStateKeys.VERSION_TIME_BACKFILLED):
            await graph.update_node(connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.VERSION_TIME_BACKFILLED: True})
        observed = await budget.observed()
        log_event(logger, "version_time.run", pending=pending, reads=reads)
        return {
            "pending": pending,
            "readsLastHour": observed,
            # A duration, so epoch ms like every stored time: what is owed at the last hour's read rate.
            "etaMs": pending * _HOUR_MS // observed if pending and observed else (0 if not pending else None),
        }
    except asyncio.CancelledError:
        raise
    except Exception as error:
        error_class.log_failure(logger, "sync_step.failed", error, level=logging.WARNING, step="version_times")
        return None


async def _spend(
    connector: Any, graph: IGraphDBProvider, budget: _Budget, limit: int, doc: dict[str, Any], halted: Callable[[], bool],  # noqa: ANN401
    deadline: float,
) -> tuple[bool | None, bool]:
    """Read one record within the budget: (what next, whether the read settled the record). What next: None, nothing was
    read (the hour's budget is spent, the credential was stopped by any instance, or this run was stopped meanwhile); True,
    stop the run after this read (a throttle); False, go on."""
    if await budget.stopped():
        return None, False
    key = await budget.take(limit)
    if key is None:
        return None, False
    # Asked again once the read is taken: another instance's throttle stored while the budget call was awaited stops this one too.
    if halted() or await budget.stopped():
        # No read starts, and the read taken is given back.
        await budget.give_back(key)
        return None, False
    read, settled = await _read_one(connector, graph, doc, deadline - time.monotonic())
    if read.throttled:
        await budget.stop()
        return True, False
    return False, settled
