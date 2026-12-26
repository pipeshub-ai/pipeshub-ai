"""Periodic cleanup of temporary sandbox artifacts.

Runs as a background asyncio task, cleaning up:
1. Local temp directories older than the configured TTL.
2. Artifacts stuck in `PENDING_RECONCILE` (blob version write succeeded,
   graph-side bookkeeping update failed) — see `reconcile_pending_artifacts`.

Configuration via environment variables:
- ARTIFACT_TEMP_TTL_HOURS: Hours before a temp directory is deleted (default: 1)
- ARTIFACT_CLEANUP_INTERVAL_MINUTES: Minutes between cleanup runs (default: 30)
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from typing import Any

from app.core.org_context import spawn_detached
from app.core.org_jobs import for_each_org
from app.sandbox import roots

logger = logging.getLogger(__name__)

DEFAULT_TTL_HOURS = 1
DEFAULT_INTERVAL_MINUTES = 30

_cleanup_task: asyncio.Task | None = None
# A slow-drip repair path (a rare failure mode), not a bulk migration: one sweep reads at most this many marked records,
# a page at a time in key order, and the next sweep resumes after the last one read.
_RECONCILE_PAGE = 200
_MAX_RECONCILE_ROWS_PER_SWEEP = 2000
# The key an org's next sweep resumes after, set only when a sweep stopped at its row bound or on a failed read: markers
# that keep failing never hold the ones behind them back. A short page ends a round, and the next sweep starts over.
_reconcile_after: dict[str, str] = {}


async def reconcile_pending_artifacts(graph_provider: Any, blob_store: Any, org_id: str) -> int:
    """Repair ``org_id``'s artifacts left `PENDING_RECONCILE` by `VersionManager.add_version` (see
    `complete_pending_version`), reading the marked records a page at a time in key order. Returns how many were
    repaired; a record that fails is logged and left marked for a later sweep."""
    from app.config.constants.arangodb import CollectionNames
    from app.services.artifact_registry.versioning import (
        PENDING_RECONCILE_REASON,
        complete_pending_version,
    )

    reconciled = read = 0
    after = _reconcile_after.pop(org_id, None)
    while read < _MAX_RECONCILE_ROWS_PER_SWEEP:
        limit = min(_RECONCILE_PAGE, _MAX_RECONCILE_ROWS_PER_SWEEP - read)
        try:
            page = await graph_provider.get_documents_paginated(
                CollectionNames.RECORDS.value, limit=limit,
                filters={"reason": PENDING_RECONCILE_REASON, "orgId": org_id},
                sort_field="_key", after_key=after, raise_on_error=True,
            )
        except Exception:
            logger.exception("reconcile_pending_artifacts: failed to query PENDING_RECONCILE records")
            if after is not None:
                _reconcile_after[org_id] = after
            return reconciled
        for record in page:
            artifact_id = record.get("_key") or record.get("id")
            if not artifact_id or not record.get("externalRecordId"):
                logger.warning(
                    "reconcile_pending_artifacts: skipping malformed PENDING_RECONCILE record: %s",
                    artifact_id or "<unknown>",
                )
                continue
            try:
                # The page was read before this row's turn: a write may have completed the version since, or moved past it.
                current = await graph_provider.get_document(
                    str(artifact_id), CollectionNames.RECORDS.value, raise_on_error=True,
                )
                if (current or {}).get("reason") == PENDING_RECONCILE_REASON and await complete_pending_version(
                    graph_provider=graph_provider, blob_store=blob_store, org_id=org_id, record=current,
                ):
                    reconciled += 1
            except Exception:
                logger.exception("reconcile_pending_artifacts: failed to reconcile artifact=%s", artifact_id)
        read += len(page)
        if len(page) < limit or not page:
            return reconciled
        after = str(page[-1].get("_key") or page[-1].get("id"))
    _reconcile_after[org_id] = after
    return reconciled


async def _reconcile_each_org(graph_provider: Any, blob_store: Any) -> int:  # noqa: ANN401
    """``reconcile_pending_artifacts`` once per org, under that org's context: the store answers a records read only
    for the org it is bound to. Returns how many artifacts were repaired."""
    repaired: list[int] = []

    async def one(org_id: str) -> None:
        repaired.append(await reconcile_pending_artifacts(graph_provider, blob_store, org_id))

    await for_each_org(graph_provider, "artifact_reconcile", one, logger)
    return sum(repaired)


def _get_ttl_seconds() -> int:
    try:
        hours = float(os.environ.get("ARTIFACT_TEMP_TTL_HOURS", str(DEFAULT_TTL_HOURS)))
    except (ValueError, TypeError):
        logger.warning("Invalid ARTIFACT_TEMP_TTL_HOURS, using default %s", DEFAULT_TTL_HOURS)
        hours = float(DEFAULT_TTL_HOURS)
    return int(hours * 3600)


def _get_interval_seconds() -> int:
    try:
        minutes = float(os.environ.get("ARTIFACT_CLEANUP_INTERVAL_MINUTES", str(DEFAULT_INTERVAL_MINUTES)))
    except (ValueError, TypeError):
        logger.warning("Invalid ARTIFACT_CLEANUP_INTERVAL_MINUTES, using default %s", DEFAULT_INTERVAL_MINUTES)
        minutes = float(DEFAULT_INTERVAL_MINUTES)
    return int(minutes * 60)


def _cleanup_temp_directories(sandbox_root: str, ttl_seconds: int) -> int:
    """Remove execution directories older than *ttl_seconds*.

    Returns the number of directories removed.
    """
    if not os.path.isdir(sandbox_root):
        return 0

    now = time.time()
    removed = 0

    for entry in os.scandir(sandbox_root):
        if not entry.is_dir():
            continue
        try:
            age = now - entry.stat().st_mtime
            if age > ttl_seconds:
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
        except OSError:
            pass

    return removed


def _sweep_roots(ttl: int) -> int:
    """Remove the expired run directories under every executor's sandbox root; returns how many."""
    from app.sandbox.local_executor import _sandbox_root as local_root
    total_removed = _cleanup_temp_directories(local_root(), ttl)

    try:
        from app.sandbox.docker_executor import _sandbox_root as docker_root
        total_removed += _cleanup_temp_directories(docker_root(), ttl)
    except ImportError:
        pass

    # SANDBOX_MODE=broker (the shipped default) keeps each run's output here until it is uploaded (CLEANUP-2).
    total_removed += _cleanup_temp_directories(roots.sandbox_root(roots.BROKER), ttl)
    return total_removed


async def _cleanup_loop(graph_provider: Any = None, blob_store: Any = None) -> None:
    """Background loop that periodically cleans up sandbox temp dirs and,
    when `graph_provider`/`blob_store` are supplied, reconciles artifacts
    stuck in `PENDING_RECONCILE`. The first pass runs at once, so a restarted
    process clears what the previous one left."""
    interval = _get_interval_seconds()
    ttl = _get_ttl_seconds()

    logger.info(
        "Artifact cleanup started: interval=%ds, ttl=%ds, reconcile=%s",
        interval, ttl, graph_provider is not None and blob_store is not None,
    )

    while True:
        try:
            total_removed = _sweep_roots(ttl)
            if total_removed > 0:
                logger.info("Artifact cleanup: removed %d expired directories", total_removed)

            if graph_provider is not None and blob_store is not None:
                reconciled = await _reconcile_each_org(graph_provider, blob_store)
                if reconciled > 0:
                    logger.info("Artifact cleanup: reconciled %d pending artifacts", reconciled)

            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            logger.info("Artifact cleanup task cancelled")
            break
        except Exception:
            logger.exception("Error in artifact cleanup loop")
            await asyncio.sleep(interval)


def start_cleanup_task(graph_provider: Any = None, blob_store: Any = None) -> asyncio.Task:
    """Start the background cleanup task. Idempotent -- returns existing task if running.

    `graph_provider`/`blob_store` are optional so existing no-arg call sites
    keep working with temp-directory cleanup only; pass both to also enable
    the `PENDING_RECONCILE` repair pass.
    """
    global _cleanup_task
    if _cleanup_task is not None and not _cleanup_task.done():
        return _cleanup_task

    _cleanup_task = spawn_detached(_cleanup_loop(graph_provider, blob_store), name="artifact_cleanup")
    return _cleanup_task


def stop_cleanup_task() -> None:
    """Cancel the background cleanup task if running."""
    global _cleanup_task
    if _cleanup_task is not None and not _cleanup_task.done():
        _cleanup_task.cancel()
        _cleanup_task = None
