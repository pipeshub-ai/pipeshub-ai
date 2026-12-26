"""Watch the vector database's search working set against its memory, and say so in the logs.

``IVectorDBService.memory_report`` estimates what every search touches and compares
it with the memory the store has. Until now only an admin route read it, so an
index that outgrew its container slowed search for days with nothing in the
logs. This runs the report at service start and then every
``VECTOR_DB_MEMORY_CHECK_INTERVAL_S`` seconds (hourly by default, 0 turns it off),
logs each report as ``vector_db.memory_report``, sets the gauges in
``vector_memory_metrics``, and writes one WARNING when the working set first
outgrows the memory (and one INFO when it fits again), not one per tick.

A store whose provider returns no report (OpenSearch, Redis, pgvector manage
their own memory) is a no-op: the first tick finds that, closes its client and
every later tick returns at once.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from typing import TYPE_CHECKING

from app import platform_events
from app.core.periodic import run_periodic
from app.services.vector_db.qdrant.memory_sizing import (
    MIN_INDEX_BYTES_TO_WARN,
    RECOMMEND_SEGMENT_CAP,
    STATUS_INSUFFICIENT,
    STATUS_LAYOUT_COLD,
    STATUS_OK,
    STATUS_UNKNOWN,
)
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import VectorDBMemoryReport

    # Told each report and the provider it came from, after the guardrail has logged it (the layout autotuner).
    ReportObserver = Callable[[VectorDBMemoryReport, IVectorDBService], Awaitable[object]]

CHECK_INTERVAL_ENV = "VECTOR_DB_MEMORY_CHECK_INTERVAL_S"
DEFAULT_CHECK_INTERVAL_S = 3600.0
# The report reads every collection's configuration; more often than this is load for no news.
MIN_CHECK_INTERVAL_S = 60.0
# About 12 s on a loaded 5M-point Qdrant; a report that takes longer is a store in trouble.
REPORT_TIMEOUT_S = 120.0
# Long enough for the autotuner to move five payload indexes on a collection of ~10M points.
OBSERVER_TIMEOUT_S = 600.0
JOB_NAME = "vector_db_memory"

# Only Qdrant reports today; these name what to raise. Kept here, not on the
# report, because the report's HTTP body is a contract with the Services page.
LIMIT_ENV = "QDRANT_MEMORY_LIMIT"
HELM_LIMIT_VALUE = "qdrant.resources.limits.memory"
SIZING_DOC = "docs/deployment/vector-db-sizing.md"
# Says when the autotuner acts rather than promising it will: an operator may have placed the copy cold, turned the
# autotuner off or to plan, or run a Qdrant older than 1.19, which has no tiers.
AUTOTUNE_FIX = (
    "on Qdrant 1.19+ with QDRANT_MEMORY_LIMIT set, VECTOR_STORAGE_AUTOTUNE=auto (the default; plan only logs) and "
    "no VECTOR_MEMORY_* tier or preset chosen, the layout autotuner pins a TurboQuant or binary copy and caches the "
    "graph once they fit; to place "
    "them yourself on 1.19+, set VECTOR_MEMORY_QUANTIZED=pinned, VECTOR_MEMORY_HNSW=cached and "
    "VECTOR_STORAGE_RECONCILE_ENABLED=true"
)
SEGMENT_CAP_ENV = "QDRANT_MAX_SEGMENT_SIZE_KB"

_GIB = 1024**3


def check_interval_s(raw: str | None = None) -> float | None:
    """Seconds between reports from ``VECTOR_DB_MEMORY_CHECK_INTERVAL_S``, or None when it is 0 (off).

    Unset or unreadable is the hourly default; a value below a minute is raised to a minute.
    """
    value = os.getenv(CHECK_INTERVAL_ENV) if raw is None else raw
    if value is None or not str(value).strip():
        return DEFAULT_CHECK_INTERVAL_S
    try:
        seconds = float(value)
    except ValueError:
        return DEFAULT_CHECK_INTERVAL_S
    if not math.isfinite(seconds) or seconds < 0:  # NaN, infinite (1e309 parses as inf) or negative
        return DEFAULT_CHECK_INTERVAL_S
    if seconds == 0:
        return None
    return max(seconds, MIN_CHECK_INTERVAL_S)


def _gib(value: int | None) -> float | None:
    return None if value is None else round(value / _GIB, 1)


class MemoryGuardrail:
    """What the last report said, so a state is announced once when it starts, not every tick."""

    def __init__(self, logger: logging.Logger, *, store: str) -> None:
        self._logger = logger
        self._store = store
        # The last status that decides the warning: ok or insufficient. An unknown
        # report (no limit to compare with) neither raises nor clears it.
        self._state: str | None = None
        # The same for writing (search plus the page cache of the largest merge), announced on its own.
        self._write_state: str | None = None
        self._unknown_hinted = False
        self._cold_warned = False
        self._failing = False
        self.unsupported = False

    def observe(self, report: VectorDBMemoryReport | None) -> None:
        self._failing = False
        if report is None:
            self.unsupported = True
            log_event(self._logger, "vector_db.memory_report", level=logging.DEBUG,
                      store=self._store, status="unsupported")
            return

        self._export(report)
        log_event(
            self._logger, "vector_db.memory_report",
            store=self._store,
            status=report.status,
            needed_bytes=report.needed_bytes,
            index_bytes=report.index_bytes,
            base_bytes=report.base_bytes,
            available_bytes=report.available_bytes,
            available_source=report.available_source,
            points=report.points,
            nodes=report.nodes,
            collections=len(report.collections),
            write_status=report.write_status,
            write_needed_bytes=report.write_needed_bytes,
            recommendation=report.recommendation,
        )
        self._observe_writing(report)
        self._observe_layout(report)
        if report.status == STATUS_INSUFFICIENT:
            if self._state != STATUS_INSUFFICIENT:
                log_event(
                    self._logger, "vector_db.memory_insufficient", level=logging.WARNING,
                    store=self._store,
                    needed_bytes=report.needed_bytes,
                    available_bytes=report.available_bytes,
                    available_source=report.available_source,
                    base_bytes=report.base_bytes,
                    needed_gib=_gib(report.needed_bytes),
                    available_gib=_gib(report.available_bytes),
                    points=report.points,
                    limit_env=LIMIT_ENV,
                    helm_value=HELM_LIMIT_VALUE,
                    docs=SIZING_DOC,
                )
            self._state = STATUS_INSUFFICIENT
        elif report.status in (STATUS_OK, STATUS_LAYOUT_COLD):
            if self._state == STATUS_INSUFFICIENT:
                log_event(
                    self._logger, "vector_db.memory_recovered",
                    store=self._store,
                    needed_bytes=report.needed_bytes,
                    available_bytes=report.available_bytes,
                )
            self._state = STATUS_OK
        elif report.status == STATUS_UNKNOWN:
            if (not self._unknown_hinted and self._state != STATUS_INSUFFICIENT
                    and report.index_bytes >= MIN_INDEX_BYTES_TO_WARN):
                # Without a stated limit only the host's RAM is known, which can prove
                # a shortfall but never that memory is enough.
                log_event(
                    self._logger, "vector_db.memory_limit_unknown",
                    store=self._store,
                    needed_bytes=report.needed_bytes,
                    needed_gib=_gib(report.needed_bytes),
                    limit_env=LIMIT_ENV,
                    docs=SIZING_DOC,
                )
                self._unknown_hinted = True

    def _observe_layout(self, report: VectorDBMemoryReport) -> None:
        """One WARNING when a collection's quantized copy or graph is first seen cold (the first report runs at
        start-up), one INFO when none is any more."""
        cold = [fp for fp in report.collections if fp.cold_hot_path]
        if cold and not self._cold_warned:
            log_event(
                self._logger, "vector_db.layout_cold_hot_path", level=logging.WARNING,
                store=self._store,
                collections=",".join(f"{fp.name}:{'+'.join(fp.cold_hot_path)}" for fp in cold),
                cold_bytes=report.cold_hot_path_bytes,
                cold_gib=_gib(report.cold_hot_path_bytes),
                needed_gib=_gib(report.needed_bytes),
                available_gib=_gib(report.available_bytes),
                fix=AUTOTUNE_FIX,
                docs=SIZING_DOC,
            )
        elif not cold and self._cold_warned:
            log_event(self._logger, "vector_db.layout_hot_path_warm", store=self._store)
        self._cold_warned = bool(cold)

    def _observe_writing(self, report: VectorDBMemoryReport) -> None:
        """Warn once when indexing would not fit (search fits or not), and say when it does again."""
        if report.write_status == STATUS_INSUFFICIENT:
            if self._write_state != STATUS_INSUFFICIENT:
                log_event(
                    self._logger, "vector_db.memory_insufficient_for_writes", level=logging.WARNING,
                    store=self._store,
                    write_needed_bytes=report.write_needed_bytes,
                    available_bytes=report.available_bytes,
                    write_needed_gib=_gib(report.write_needed_bytes),
                    available_gib=_gib(report.available_bytes),
                    recommendation=report.recommendation,
                    cap_env=SEGMENT_CAP_ENV if report.recommendation == RECOMMEND_SEGMENT_CAP else None,
                    limit_env=LIMIT_ENV,
                    docs=SIZING_DOC,
                )
            self._write_state = STATUS_INSUFFICIENT
        elif report.write_status == STATUS_OK:
            if self._write_state == STATUS_INSUFFICIENT:
                log_event(
                    self._logger, "vector_db.memory_recovered_for_writes",
                    store=self._store,
                    write_needed_bytes=report.write_needed_bytes,
                    available_bytes=report.available_bytes,
                )
            self._write_state = STATUS_OK

    def failed(self, exc: BaseException) -> None:
        """A report that could not be read: WARNING the first time in a row, DEBUG after."""
        log_failure(
            self._logger, "vector_db.memory_report", exc,
            level=None if not self._failing else logging.DEBUG,
            store=self._store,
            include_error_text=False,
        )
        self._failing = True

    def _export(self, report: VectorDBMemoryReport) -> None:
        platform_events.emit(
            "vector_db.memory.reported",
            store=self._store,
            needed_bytes=report.needed_bytes,
            index_bytes=report.index_bytes,
            points=report.points,
            insufficient=report.status == STATUS_INSUFFICIENT,
            available_bytes=report.available_bytes,
            available_source=report.available_source,
            write_needed_bytes=report.write_needed_bytes,
            write_insufficient=report.write_status == STATUS_INSUFFICIENT,
        )

async def check_once(
    guard: MemoryGuardrail,
    get_provider: Callable[[], Awaitable[IVectorDBService]],
    observers: Sequence[ReportObserver] = (),
) -> None:
    """One report: read it, log it, hand it to ``observers``; never raise (but for cancellation)."""
    if guard.unsupported:
        return
    try:
        provider = await get_provider()
        report = await asyncio.wait_for(provider.memory_report(), REPORT_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        guard.failed(exc)
        return
    guard.observe(report)
    if report is None:
        return
    for observer in observers:
        try:
            # A store slow behind its optimizer must not stall the reports and gauges; an observer is
            # level-triggered, so one cut short resumes on the next report.
            await asyncio.wait_for(observer(report, provider), OBSERVER_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_failure(guard._logger, "vector_db.memory_report.observer", exc, level=logging.WARNING,
                        include_error_text=False)


async def run_memory_guardrail(
    make_provider: Callable[[], Awaitable[IVectorDBService]],
    *,
    logger: logging.Logger,
    store: str,
    interval_s: float,
    should_run: Callable[[], bool] = lambda: True,
    observers: Sequence[ReportObserver] = (),
) -> None:
    """Report now and every ``interval_s`` seconds until cancelled. Start it with ``spawn_detached``.

    ``make_provider`` opens the client the reports use; it is called on the first
    tick that runs and again after a failed open. ``should_run`` is asked on every
    tick, so only one of several worker processes reports.
    """
    guard = MemoryGuardrail(logger, store=store)
    provider: IVectorDBService | None = None

    async def get_provider() -> IVectorDBService:
        nonlocal provider
        if provider is None:
            provider = await make_provider()
        return provider

    async def tick() -> None:
        nonlocal provider
        if guard.unsupported or not should_run():
            return
        await check_once(guard, get_provider, observers)
        if guard.unsupported and provider is not None:
            await _close(provider, logger)
            provider = None

    try:
        await run_periodic(JOB_NAME, interval_s, tick)
    finally:
        if provider is not None:
            await _close(provider, logger)


async def _close(provider: IVectorDBService, logger: logging.Logger) -> None:
    try:
        await provider.disconnect()
    except Exception as exc:
        log_failure(logger, "vector_db.memory_report.close", exc, level=logging.DEBUG)
