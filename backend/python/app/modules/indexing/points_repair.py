"""Re-index the COMPLETED records whose virtual record has no vector points left.

Such a record is listed and readable but never found by search, and nothing else notices it: the orphan sweeps act on virtual
records nobody holds, and the stranded sweep on records still waiting. It is what a delete or purge that ran under a duplicate's
attach left behind before the virtual record guard existed, and what a vector store loss leaves.

Bounded per organisation and run (a few pages of records, a few requeues), resumed from a cursor kept in the key-value store, at
most once per interval, on the replica that holds the recovery lock. Each record is tried once per content revision: one that
indexes to no points again is reported and left until its content changes. The revisions tried are kept with the cursor, not
on the record, with the records already reported, so a restart does not report them again. It deletes nothing.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.code_graph.connectors import is_repo_file_without_points
from app.modules.indexing.record_republish import forced_reindex_event
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.pipeline.parse_now import is_folder_record
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    PENDING_VIRTUAL_RECORD_ID,
    is_live_record,
)
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.messaging.config import Topic
from app.services.principal_lifecycle.purge_results import org_purge_requested
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.modules.indexing.run import IndexingPipeline
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MODE_OFF, MODE_DRY_RUN, MODE_ON = "off", "dry_run", "on"
_NO_REV = "-"
# Records whose re-index this org's state remembers (record key to the content revision tried), oldest dropped first.
TRIED_CAP = 5000

Publish = Callable[[str, dict], Awaitable[Any]]

# The records reported as given up whose state write failed, by org (record key to the revision reported): kept so the next
# pass does not report them again and its save retries them. A marker counts only for the revision the state's tried map
# holds: another replica may have requeued a newer revision meanwhile, and that one must be reported on its own.
_unsaved_reported: dict[str, dict[str, str]] = {}

STATE_DIRECTORY = "/services/indexing/pointsRepair/"
# Daily: the virtual record guard keeps new records from losing their points, so the sweep heals an old backlog or a vector
# store loss, and an hourly pass over every organisation buys nothing for its cost.
DEFAULT_INTERVAL_S = 86_400.0


def state_key(org_id: str) -> str:
    return f"{STATE_DIRECTORY}{org_id}"


@dataclass(frozen=True)
class RepairSettings:
    mode: str = MODE_ON
    interval_s: float = DEFAULT_INTERVAL_S
    grace_ms: int = 900_000
    max_requeues: int = 20
    page_size: int = 500
    max_pages: int = 4
    # One pass newly giving up on this many records is a loss of vector data, not one record's content: one ERROR for it.
    alert_given_up: int = 20

    @classmethod
    def from_env(cls) -> RepairSettings:
        mode = (os.getenv("POINTS_REPAIR_MODE") or MODE_ON).strip().lower()
        return cls(
            mode=mode if mode in (MODE_OFF, MODE_DRY_RUN, MODE_ON) else MODE_ON,
            interval_s=_env_float("POINTS_REPAIR_INTERVAL_SECONDS", DEFAULT_INTERVAL_S),
            grace_ms=int(_env_float("POINTS_REPAIR_GRACE_SECONDS", 900.0) * 1000),
            max_requeues=int(_env_float("POINTS_REPAIR_MAX_REQUEUES", 20)),
            page_size=max(1, int(_env_float("POINTS_REPAIR_PAGE_SIZE", 500))),
            max_pages=max(1, int(_env_float("POINTS_REPAIR_MAX_PAGES", 4))),
            alert_given_up=max(1, int(_env_float("POINTS_REPAIR_ALERT_GIVEN_UP", 20))),
        )


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


@dataclass
class RepairResult:
    scanned: int = 0
    probed_vrids: int = 0
    missing: int = 0
    requeued: int = 0
    skipped_budget: int = 0
    given_up: int = 0
    # Of those, the records reported for the first time this pass.
    newly_given_up: int = 0


def _key(record: dict[str, Any]) -> str:
    return str(record.get("_key") or record.get("id") or "")


def _rev(record: dict[str, Any]) -> str:
    return str(record.get("contentRev") or _NO_REV)


def _candidate(record: dict[str, Any], indexed_before_ms: int) -> bool:
    """A searchable copy that should have points: live, indexed with a virtual record of its own, not mid-swap, not a folder or
    placeholder, and indexed long enough ago that an attach or swap in flight is left alone."""
    indexed_at = record.get("lastIndexTimestamp")
    return (
        is_live_record(record)
        and record.get(HAS_INDEXED_COPY) is True
        and bool(record.get("virtualRecordId"))
        and not record.get(PENDING_VIRTUAL_RECORD_ID)
        and not record.get("isPlaceholder")
        and not is_folder_record(record)
        # Indexed to no points on purpose.
        and not is_repo_file_without_points(
            record.get("connectorName"), record.get("recordType"), record.get("recordName"), record.get("externalRecordId"))
        and isinstance(indexed_at, (int, float))
        and indexed_at < indexed_before_ms
    )


async def repair_completed_without_points(
    *,
    org_id: str,
    graph_provider: IGraphDBProvider,
    pipeline: IndexingPipeline,
    publish: Publish,
    config_service: ConfigurationService,
    logger: logging.Logger,
    settings: RepairSettings,
    rebuild_running: Callable[[], Awaitable[bool]],
    now_ms: int | None = None,
) -> RepairResult | None:
    """One bounded pass for the organisation (bound by the caller). ``None`` when it is off or not due yet."""
    if settings.mode == MODE_OFF:
        return None
    now = now_ms if now_ms is not None else get_epoch_timestamp_in_ms()
    state = await config_service.get_config(state_key(org_id), default=None, raise_on_error=True)
    if not isinstance(state, dict):
        state = {}
    last_run = state.get("lastRunAt")
    if isinstance(last_run, (int, float)) and now - last_run < settings.interval_s * 1000:
        return None
    # Liveness first: a deleted org never saves a state key, so it reaches here every pass and must stay cheap.
    if not await _org_live(graph_provider, config_service, org_id):
        # Its state key is erased with the org: writing it again would outlive the erase.
        logger.info("points repair skipped: org %s is deleted or being erased", org_id)
        return None
    if await rebuild_running():
        logger.info("points repair skipped: rebuild in progress (org %s)", org_id)
        return None

    apps = sorted(
        str(app.get("_key") or app.get("id"))
        for app in await graph_provider.get_org_apps(org_id, active_only=True, raise_on_error=True) or []
        if (app.get("_key") or app.get("id")) and app.get("status") != APP_STATUS_DELETING
    )
    tried = state.get("tried")
    tried = {str(k): str(v) for k, v in tried.items()} if isinstance(tried, dict) else {}
    # Each source filtered before they are merged: a stale in-memory marker must not replace a stored one that still counts.
    reported = {**_matching(_unsaved_reported.get(org_id), tried), **_matching(state.get("reported"), tried)}
    result = RepairResult()
    if not apps:
        await _save(config_service, org_id, None, None, now, tried, reported)
        return result

    index = apps.index(state["connectorId"]) if state.get("connectorId") in apps else 0
    after = state.get("afterKey") if state.get("connectorId") == apps[index] else None
    first = index
    run = _Pass(org_id, graph_provider, pipeline, publish, logger, settings, now, result, tried, reported)
    pages = 0
    try:
        while pages < settings.max_pages:
            connector_id = apps[index]
            page = await graph_provider.get_documents_paginated(
                CollectionNames.RECORDS.value,
                limit=settings.page_size,
                filters={"connectorId": connector_id, "indexingStatus": ProgressStatus.COMPLETED.value, "orgId": org_id},
                sort_field="_key",
                after_key=after,
                raise_on_error=True,
            ) or []
            pages += 1
            result.scanned += len(page)
            resume_after, stopped = await _repair_page(page, after, run)
            if stopped:
                after = resume_after
                break
            if len(page) < settings.page_size:
                index, after = (index + 1) % len(apps), None
                if index == first:
                    break
            else:
                after = resume_after
    finally:
        # Also on a failure part-way: those give-ups are saved as reported, so this is the only pass that can alert on them.
        if result.newly_given_up >= settings.alert_given_up:
            logger.error(
                "points_repair.given_up_surge: org %s: %d records still have no vector points after their repair this pass "
                "(a vector store loss?); each is reported once above",
                org_id, result.newly_given_up,
            )
        # Also on a failure part-way: the re-indexes already sent must not be sent again next run.
        await _save(config_service, org_id, apps[index], after, now, run.tried, run.reported)
    logger.info("points_repair org=%s mode=%s %s", org_id, settings.mode, asdict(result))
    return result


async def _org_live(graph_provider: IGraphDBProvider, config_service: ConfigurationService, org_id: str) -> bool:
    """Whether the org is neither deleted (its graph node is gone or inactive) nor asked to be erased. A failed read raises."""
    org = await graph_provider.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
    if not org or org.get("isActive") is False:
        return False
    return not await org_purge_requested(config_service, org_id)


@dataclass
class _Pass:
    org_id: str
    graph_provider: IGraphDBProvider
    pipeline: IndexingPipeline
    publish: Publish
    logger: logging.Logger
    settings: RepairSettings
    now: int
    result: RepairResult
    tried: dict[str, str]
    # Of those, the records already reported as given up (key to the revision reported): it indexed to no points again.
    reported: dict[str, str]
    # Virtual records re-indexed (or that would be) this pass: all their holders share them, so one holder heals the rest.
    repaired_vrids: set[str] = field(default_factory=set)
    acted: int = 0


async def _repair_page(page: list[dict[str, Any]], after: str | None, run: _Pass) -> tuple[str | None, bool]:
    """Probe the page's candidates and re-index those with no points, in key order. Returns the key to resume after, and
    whether the requeue budget stopped the page (the rest is then found again next run)."""
    result, settings = run.result, run.settings
    candidates = {_key(r) for r in page if _candidate(r, run.now - settings.grace_ms)}
    vrids = list(dict.fromkeys(str(r["virtualRecordId"]) for r in page if _key(r) in candidates))
    result.probed_vrids += len(vrids)
    without = set(await run.pipeline.virtual_records_without_points(vrids)) if vrids else set()

    def repairable(record: dict[str, Any]) -> bool:
        return _key(record) in candidates and str(record.get("virtualRecordId")) in without

    def tried_this_rev(record: dict[str, Any]) -> bool:
        return run.tried.get(_key(record)) == _rev(record)

    for record in page:
        if _key(record) in run.tried and (not repairable(record) or not tried_this_rev(record)):
            # Its re-index found points, or its content changed since: a later loss is a new case.
            del run.tried[_key(record)]
            run.reported.pop(_key(record), None)

    resume_after = after
    for position, record in enumerate(page):
        vrid = str(record.get("virtualRecordId") or "")
        if not repairable(record) or vrid in run.repaired_vrids:
            resume_after = _key(record)
            continue
        if tried_this_rev(record):
            result.given_up += 1
            if run.reported.get(_key(record)) != _rev(record):
                run.reported[_key(record)] = _rev(record)
                result.newly_given_up += 1
                # One record's content; the next content change tries it again.
                run.logger.warning(
                    "points_repair.given_up: record %s (virtual record %s) still has no vector points after its repair; "
                    "left until its content changes", _key(record), vrid,
                )
            resume_after = _key(record)
            continue
        if run.acted >= settings.max_requeues:
            result.skipped_budget += sum(
                1 for r in page[position:] if repairable(r) and not tried_this_rev(r)
            )
            return resume_after, True
        result.missing += 1
        run.repaired_vrids.add(vrid)
        if settings.mode == MODE_DRY_RUN:
            run.logger.info("points_repair.would_requeue: record %s (virtual record %s)", _key(record), vrid)
            run.acted += 1
        elif await _requeue(record, run):
            result.requeued += 1
            run.acted += 1
        resume_after = _key(record)
    return resume_after, False


async def _requeue(record: dict[str, Any], run: _Pass) -> bool:
    """Force re-index the record when it is still as the page read it and its virtual record still has no points, checked
    again under the virtual record's guard. Publish first, then QUEUED (compare-and-set); the revision tried is saved with
    the cursor."""
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    graph_provider, logger = run.graph_provider, run.logger
    key, vrid = _key(record), str(record["virtualRecordId"])
    fresh = await graph_provider.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True)
    if (
        not fresh
        or not is_live_record(fresh)
        or fresh.get("indexingStatus") != ProgressStatus.COMPLETED.value
        or fresh.get("virtualRecordId") != vrid
        or fresh.get(PENDING_VIRTUAL_RECORD_ID)
        or _rev(fresh) != _rev(record)
    ):
        return False
    try:
        async with guard_virtual_record(f"repair:{vrid}", run.org_id, vrid):
            if not await run.pipeline.virtual_records_without_points([vrid]):
                return False
            event = await forced_reindex_event(graph_provider, fresh, refresh_paid_outputs=False)
            if await run.publish(Topic.RECORD_EVENTS.value, event) is False:
                raise RuntimeError(f"re-index event for record {key} was not published")
    except VirtualRecordBusy:
        return False
    try:
        await graph_provider.compare_and_set_indexing_status(
            [key], ProgressStatus.COMPLETED.value, ProgressStatus.QUEUED.value
        )
    except Exception as exc:
        logger.warning("points_repair: re-index of %s published but not marked QUEUED: %s", key, error_text(exc))
    _ = run.tried.pop(key, None)
    run.reported.pop(key, None)
    run.tried[key] = _rev(fresh)
    while len(run.tried) > TRIED_CAP:
        del run.tried[next(iter(run.tried))]
    logger.info("points_repair.requeued: record %s (virtual record %s)", key, vrid)
    return True


async def vector_rebuild_running(config_service: ConfigurationService) -> bool:
    """Whether a vector store rebuild or cleanup is under way: records are then expected to have no points for a while."""
    from app.services.vector_db import rebuild_state

    redis = await rebuild_state.redis_from_config_service(config_service)
    try:
        if await rebuild_state.get_cleanup_phase(redis) == rebuild_state.PHASE_DROPPING:
            return True
        return await rebuild_state.job_running(redis)
    finally:
        await redis.aclose()


async def _save(
    config_service: ConfigurationService, org_id: str, connector_id: str | None, after: str | None, now: int,
    tried: dict[str, str], reported: dict[str, str],
) -> None:
    kept = _matching(reported, tried)
    # Remembered until a write lands: a failed one (raised) must not make the next pass report these again. All of them, not
    # only those still in tried: the stored tried map, unchanged by the failed write, may still hold one this pass evicted.
    _unsaved_reported[org_id] = dict(reported)
    def mutate(current: object) -> dict[str, Any]:
        # A pass that overlapped this one (no concurrency manager) may have reported records too: keep those that still count.
        stored = current.get("reported") if isinstance(current, dict) else None
        return {
            "connectorId": connector_id, "afterKey": after, "lastRunAt": now, "tried": tried,
            "reported": {**_matching(stored, tried), **kept},
        }

    await config_service.update_config(state_key(org_id), mutate)
    _unsaved_reported.pop(org_id, None)


def _matching(reported: object, tried: dict[str, str]) -> dict[str, str]:
    """The markers of ``reported`` (record key to the revision reported) that name the revision ``tried`` holds."""
    if not isinstance(reported, dict):
        return {}
    return {str(k): str(v) for k, v in reported.items() if tried.get(str(k)) == str(v)}


__all__ = [
    "MODE_DRY_RUN",
    "MODE_OFF",
    "MODE_ON",
    "TRIED_CAP",
    "RepairResult",
    "RepairSettings",
    "repair_completed_without_points",
    "state_key",
    "vector_rebuild_running",
]
