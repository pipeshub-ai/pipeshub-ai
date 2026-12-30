"""Pick up edge builds that were asked for and never finished.

The consumer acknowledges a ``buildCodeEdges`` message before the build runs,
so a build that dies with its process, raises, or is dead-lettered while another
build holds the lock leaves the repo marked ``edgeBuildPending`` with nobody
left to act on it. This sweep reads that mark and hands each stale repo back to
the same handler path the consumer uses; the lock, drained check and watermark
there make a repeat request harmless.
"""
from __future__ import annotations

import asyncio
import itertools
import random
import time
from collections import defaultdict
from typing import TYPE_CHECKING

from app import platform_events
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org, org_of
from app.core.org_jobs import for_each_org
from app.modules.code_graph import deleted_files
from app.modules.code_graph import enabled as code_graph_switch
from app.modules.code_graph.build_state import BuildStateStore, PendingBuild, is_due
from app.modules.code_graph.connectors import (
    CODE_GROUP_SUFFIX,
    NORMALIZED_CODE_TYPES,
    normalize_connector_type,
)
from app.modules.code_graph.edge_build_trigger import (
    count_unfinished_records,
    group_has_unfinished_records,
    records_updated_since,
)
from app.modules.code_graph.version import EDGE_RULES_VERSION
from app.utils.env_config import env_seconds
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.services.code_graph_event_service import CodeGraphEventService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "FULL_REBUILD_INTERVAL_SECONDS",
    "RECONCILE_INTERVAL_SECONDS",
    "RECONCILE_MAX_STARTS_PER_SWEEP",
    "reconcile_forever",
    "reconcile_once",
    "request_due_full_rebuilds",
    "request_held_builds",
    "request_missing_builds",
]

RECONCILE_INTERVAL_SECONDS = env_seconds(
    "CODE_EDGE_BUILD_RECONCILE_INTERVAL_SECONDS", 600.0
)
# A full build scans every block of a repo; after a long outage the first
# sweep would otherwise start one for every repo at once.
RECONCILE_MAX_STARTS_PER_SWEEP = 5
# Incremental builds are checked against a full one this often per repo; the
# full build's removed-edge count is the drift the incremental ones left (R-3).
FULL_REBUILD_INTERVAL_SECONDS = env_seconds(
    "CODE_EDGE_FULL_REBUILD_INTERVAL_SECONDS", 7 * 24 * 3600.0
)
_JITTER_FRACTION = 0.1
_FIRST_SWEEP_DELAY_SECONDS = (30.0, 90.0)


def _round_robin_by_org(builds: list[PendingBuild]) -> list[PendingBuild]:
    """Oldest-due first within an org, one org at a time, so one org's
    backlog cannot take every start of a sweep."""
    by_org: dict[str, list[PendingBuild]] = defaultdict(list)
    for build in sorted(builds, key=lambda b: (b.state.next_attempt_at or 0,
                                               b.state.requested_at or 0)):
        by_org[build.org_id].append(build)
    return [b for group in itertools.zip_longest(*by_org.values()) for b in group if b]


async def reconcile_once(
    graph_provider: IGraphDBProvider,
    event_service: CodeGraphEventService,
    log: Logger,
    *,
    now_ms: int | None = None,
    limit: int = RECONCILE_MAX_STARTS_PER_SWEEP,
) -> int:
    """Start builds for repos still owed one. Returns how many were started.

    A request younger than the dedupe window still has its message in flight
    and is left alone, as is a retry whose backoff has not run out and a repo
    whose builds failed for good. ``start_build`` returning False means another
    build holds the repo's lock, on this replica or another, so it is skipped too.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    store = BuildStateStore(graph_provider, log)
    owed: list[PendingBuild] = []

    async def read_org(org_id: str) -> None:
        owed.extend(await store.all(org_id, owed_only=True))
    await for_each_org(graph_provider, "code_edge_reconcile", read_org, log)
    due = [b for b in owed if is_due(b.state, now_ms)]
    started = await _start_due(event_service, log, due, limit)
    platform_events.emit("code_graph.builds.reconciled", due=len(due), waiting=len(owed) - len(due), started=started)
    return started


async def _start_due(event_service: CodeGraphEventService, log: Logger,
                     due: list[PendingBuild], limit: int) -> int:
    started = 0
    for pending in _round_robin_by_org(due):
        try:
            # The build task copies this context, so its storage and settings reads are the repo's org's.
            with for_org(pending.org_id, job="code_edge_reconcile"):
                handled = await event_service.start_build(
                    pending.org_id, pending.connector_id, pending.record_group_id,
                )
        except Exception:
            log.exception(
                "Failed to reconcile code edge build for org=%s record_group=%s",
                pending.org_id,
                pending.record_group_id,
            )
            continue
        if not handled:
            continue
        started += 1
        log.info(
            "Reconciler started an owed code edge build for org=%s record_group=%s",
            pending.org_id,
            pending.record_group_id,
        )
        if started >= limit:
            break
    return started


async def request_due_full_rebuilds(
    graph_provider: IGraphDBProvider,
    log: Logger,
    *,
    now_ms: int | None = None,
    interval_s: float = FULL_REBUILD_INTERVAL_SECONDS,
) -> int:
    """Owe a full rebuild for every built repo whose last full one is older than
    ``interval_s`` or ran under another EDGE_RULES_VERSION. The owed builds are started
    by later sweeps, within their limit.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    store = BuildStateStore(graph_provider, log)
    requested = 0

    async def request_org(org_id: str) -> None:
        nonlocal requested
        for build in await store.all(org_id):
            state = build.state
            if state.pending or state.last_build is None:
                continue
            # Edges built under another EDGE_RULES_VERSION are owed a full rebuild now, not at the weekly one.
            if state.build_version == EDGE_RULES_VERSION and state.last_full_build is not None and \
                    now_ms - state.last_full_build < interval_s * 1000:
                continue
            await store.request_full(build.org_id, build.connector_id, build.record_group_id)
            await store.mark_requested(build.org_id, build.connector_id, build.record_group_id,
                                       now_ms)
            requested += 1
    await for_each_org(graph_provider, "code_edge_full_rebuild", request_org, log)
    if requested:
        log.info("Requested scheduled full code edge rebuilds for %d repo(s)", requested)
    return requested


async def request_held_builds(
    graph_provider: IGraphDBProvider,
    log: Logger,
    *,
    now_ms: int | None = None,
) -> int:
    """Owe a build for every built repo, not owed one, that has unfinished records or saved records a build went around.

    Its last finished file saw them and asked for nothing, so without this nobody measures how long they stay unfinished and the
    repo's edges wait on a record that never finishes. Records a build already went ahead without owe one only when something else
    changed since.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    store = BuildStateStore(graph_provider, log)
    requested = 0

    async def request_org(org_id: str) -> None:
        nonlocal requested
        for build in await store.all(org_id):
            state, group_id = build.state, build.record_group_id
            if state.pending or state.last_build is None:
                continue
            if not await group_has_unfinished_records(graph_provider, org_id, group_id):
                # Files a build went around finished since, and the build their last one asked for was lost: one build clears the count.
                if not state.stuck_files:
                    continue
            # Deletions and a full rebuild are owed too: a delete asks for nothing while a file is unfinished.
            elif state.stuck_files and await count_unfinished_records(graph_provider, org_id, group_id) <= state.stuck_files \
                    and not await records_updated_since(graph_provider, org_id, group_id, state.last_build) \
                    and state.full_request_id is None \
                    and not (await deleted_files.pending(graph_provider, org_id, group_id)).keys:
                continue
            await store.mark_requested(build.org_id, build.connector_id, group_id, now_ms)
            requested += 1
    await for_each_org(graph_provider, "code_edge_held_build", request_org, log)
    if requested:
        log.info("Requested code edge builds for %d repo(s) held by unfinished records", requested)
    return requested


async def request_missing_builds(
    graph_provider: IGraphDBProvider,
    log: Logger,
    *,
    now_ms: int | None = None,
) -> int:
    """Owe a build for every indexed repo that has no build state at all.

    A build is asked for when the last file finishes indexing, so a repo whose state is gone (an earlier release's full sync
    deleted it) or was never written would wait until its next change, and one with a file that never finishes for ever. The
    build leaves a state behind (deferred while files index), so a repo is asked for here once.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    store = BuildStateStore(graph_provider, log)
    requested = 0

    async def request_org(org_id: str) -> None:
        nonlocal requested
        connectors = sorted(
            key for app in await graph_provider.get_nodes_by_filters(
                collection=CollectionNames.APPS.value, filters={"orgId": org_id},
                return_fields=["_key", "type", "status"], raise_on_error=True,
            ) or []
            if (key := app.get("_key")) and app.get("status") != "DELETING"
            and normalize_connector_type(app.get("type")) in NORMALIZED_CODE_TYPES
        )
        if not connectors:
            return
        known = {build.record_group_id for build in await store.all(org_id)}
        for group in await graph_provider.get_nodes_by_field_in(
            collection=CollectionNames.RECORD_GROUPS.value, field_name="connectorId", field_values=connectors,
            return_fields=["_key", "orgId", "connectorId", "externalGroupId"], raise_on_error=True,
        ) or []:
            group_id = group.get("_key")
            if (not group_id or group_id in known or org_of(group) != org_id
                    or not str(group.get("externalGroupId") or "").endswith(CODE_GROUP_SUFFIX)):
                continue
            # Nothing indexed yet: the first file to finish asks. Still indexing is owed anyway: a file that never finishes is
            # never the last to, and the build's deferral is what measures how long it has been stuck.
            if not await graph_provider.count_nodes_by_filters(
                CollectionNames.RECORDS.value, {"orgId": org_id, "recordGroupId": group_id},
                {"indexingStatus": [ProgressStatus.COMPLETED.value]},
            ):
                continue
            await store.mark_requested(org_id, group["connectorId"], group_id, now_ms)
            requested += 1
    await for_each_org(graph_provider, "code_edge_missing_build", request_org, log)
    if requested:
        log.info("Requested code edge builds for %d indexed repo(s) without a build state", requested)
    return requested


async def reconcile_forever(
    graph_provider: IGraphDBProvider,
    event_service: CodeGraphEventService,
    log: Logger,
    interval_s: float = RECONCILE_INTERVAL_SECONDS,
) -> None:
    """Sweep after a short randomized delay, then every ``interval_s`` until cancelled.

    The first pass is the startup sweep. Delaying it keeps a replica that is
    crash-looping on a build from starting that build again the moment it
    comes up; jitter keeps replicas that restarted together out of lockstep.
    """
    if not code_graph_switch.CODE_GRAPH_ENABLED:
        log.info("CODE_GRAPH_ENABLED is false; code edge build reconciler not running")
        return
    await asyncio.sleep(random.uniform(*_FIRST_SWEEP_DELAY_SECONDS))
    while True:
        try:
            await request_missing_builds(graph_provider, log)
            await request_due_full_rebuilds(graph_provider, log)
            await request_held_builds(graph_provider, log)
            await reconcile_once(graph_provider, event_service, log)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_failure(log, "code_edge_reconcile.sweep_failed", e, include_error_text=False)
        await asyncio.sleep(interval_s * (1 + random.uniform(0, _JITTER_FRACTION)))
