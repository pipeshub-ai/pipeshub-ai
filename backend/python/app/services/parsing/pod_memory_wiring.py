"""Builds the pod memory guard for the parsing service from what the service already has: the governor's probe, the parse
pool, and the Docling service on localhost (see ``resource_governor/pod_memory.py``)."""
from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING

import httpx

from app.modules.parsers.parse_pool import retire_idle_parse_workers
from app.modules.parsers.pdf.docling_processor import reap_recycled_docling_workers
from app.services.resource_governor.pod_footprint import TableFootprint
from app.services.resource_governor.pod_memory import (
    DoclingView,
    PodMemoryGuard,
    resolve_mode,
)
from app.utils.memory_release import release_freed_memory

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

    from app.services.resource_governor import ResourceGovernor

# A decision that issues a ticket must not rest on an older answer.
DOCLING_VIEW_CACHE_SECONDS = 1.0
DOCLING_VIEW_TIMEOUT_SECONDS = 0.25


class HttpDoclingState:
    """What Docling's ``/health`` says (ready, models loaded, start id), cached for a second; no answer is not ready."""

    def __init__(self, url: str | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._url = (url or os.getenv("DOCLING_SERVICE_URL", "http://localhost:8081")).rstrip("/")
        self._clock = clock
        self._cached: tuple[float, DoclingView] | None = None

    async def view(self) -> DoclingView:
        now = self._clock()
        if self._cached is not None and now - self._cached[0] < DOCLING_VIEW_CACHE_SECONDS:
            return self._cached[1]
        view = DoclingView(ready=False, models_loaded=False, start_id=None)
        try:
            async with httpx.AsyncClient(timeout=DOCLING_VIEW_TIMEOUT_SECONDS) as client:
                response = await client.get(f"{self._url}/health")
            if response.status_code == 200:
                body = response.json()
                view = DoclingView(
                    ready=body.get("status") == "healthy",
                    models_loaded=bool(body.get("models_loaded")),
                    start_id=str(body["start_id"]) if body.get("start_id") is not None else None,
                    busy=bool(body.get("parse_tasks_in_flight")),
                )
        except (httpx.HTTPError, ValueError):
            pass
        self._cached = (now, view)
        return view


class PoolReclaimer:
    """Gives back what the pod only keeps warm: idle parse-pool workers, then freed heap. Off the event loop (a stop waits
    for the process) and not on the conversions' executor."""

    async def reclaim(self) -> None:
        await asyncio.to_thread(retire_idle_parse_workers)
        await asyncio.to_thread(reap_recycled_docling_workers)
        await asyncio.to_thread(release_freed_memory)


async def build_pod_memory_guard(
    governor: ResourceGovernor, *, worker_count: int, logger: logging.Logger, environ: dict[str, str] | None = None
) -> PodMemoryGuard:
    env = dict(os.environ) if environ is None else environ
    view = governor.memory_view()
    try:
        reading = await view.read()
    except Exception:  # a pod whose memory cannot be read is observed, never refused
        logger.warning("Pod memory guard: the pod's memory could not be read at start", exc_info=True)
        reading = None
    docling_workers = 1
    for name in ("DOCLING_UVICORN_WORKERS", "LOCAL_DOCLING_PARSE_WORKERS"):  # more of either: the models live in child processes
        raw = (env.get(name) or "1").strip().lower()
        if raw == "auto":  # lanes decide the number of converter children: assume more than one
            docling_workers = max(docling_workers, 2)
            continue
        try:
            docling_workers = max(docling_workers, int(raw))
        except ValueError:
            continue
    mode, why = resolve_mode(
        env, role=env.get("PIPESHUB_ROLE", "all"), source=reading.source if reading else None,
        workers=worker_count, docling_workers=docling_workers,
    )
    fraction, floor_bytes = PodMemoryGuard.headroom_settings()
    guard = PodMemoryGuard(
        view, TableFootprint(), PoolReclaimer(), HttpDoclingState(), mode=mode,
        fraction=fraction, floor_bytes=floor_bytes, logger=logger,
    )
    logger.info("Pod memory guard: mode=%s (%s) limit_bytes=%s", mode.value, why, reading.limit_bytes if reading else None)
    return guard
