"""When a licence key is entered, start the full sync that lifts each connector's access limit.

A connector limited while the install was unlicensed (``accessLimit``) is lifted only by a full sync with a licence
(``DataSourceEntitiesProcessor.lift_access_limit``). Without this, a MANUAL connector stayed limited until someone ran
it. ``watch_licence`` notices the licence becoming valid and queues those full syncs through the queue the concurrency
limit already uses (``EventService._mark_queued``'s fields, released by ``drain_queued_syncs``). When the licence
lapses, it limits those connectors at once (``limit_gated_connectors``) instead of at each one's next sync start.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.data_processor.permission_sync_gate import (
    LICENCE_MAX_AGE_SECONDS,
    gated,
    permission_sync_licensed,
    take_limited,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.failing_streak import MAIL_AFTER_FAILED_SYNCS
from app.connectors.core.sync.sync_runner import drain_queued_syncs
from app.core.org_jobs import for_each_org
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


#: Read by the Node licence notices (``ee/modules/license/license-notice.ts``): every company-wide connector that copies
#: access from its source, with its limit and sync status, as ``{"connectors": [...]}``. Storage and database connectors
#: (``gated`` false) are never in it, so they never show as limited.
LICENCE_CONNECTORS_KEY = "/services/licence/connectors"

#: Full syncs one check after another queues for a connector that is still limited, before leaving it to its schedule or a person.
MAX_QUEUED_FULL_SYNCS = 3


def _owed_full_sync(app: dict[str, Any], tries: dict[str, int]) -> tuple[dict[str, Any] | None, bool]:
    """The write that gets this limited connector its full sync (None: none now), and whether a later check must look
    at it again.

    Disabled or signed out: only owed, so the sync that enabling it starts runs full. Running or queued: that run may
    lift the limit, so it is left alone and watched; a running sync flagged here re-issued a full sync after one that
    had already lifted it. A queued sync is made full. Otherwise queued, as at the concurrency limit, for the drain to
    publish: again on a later check when a queued full sync ended with the limit still set (it failed, or read
    nothing), up to ``MAX_QUEUED_FULL_SYNCS`` times."""
    cid = app.get("_key") or app.get("id")
    status = app.get("status")
    owes = not app.get(ConnectorStateKeys.PENDING_FULL_SYNC)
    if status == "DELETING":
        return None, False
    if app.get(ConnectorStateKeys.IS_ACTIVE) is not True or app.get(ConnectorStateKeys.IS_AUTHENTICATED) is False:
        return ({ConnectorStateKeys.PENDING_FULL_SYNC: True} if owes else None), False
    if status in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value):
        return ({ConnectorStateKeys.PENDING_FULL_SYNC: True} if owes and status == AppStatus.QUEUED.value else None), True
    if tries.get(cid, 0) >= MAX_QUEUED_FULL_SYNCS:
        return None, False
    now = get_epoch_timestamp_in_ms()
    return {ConnectorStateKeys.PENDING_FULL_SYNC: True, ConnectorStateKeys.PENDING_RESYNC: True,
            "status": AppStatus.QUEUED.value, "queuedAtTimestamp": now, "updatedAtTimestamp": now}, True


async def _queue_org(
    graph_provider: IGraphDBProvider, logger: logging.Logger, tries: dict[str, int], queued: list[str],
    failed: list[str], watched: list[str], parked: list[str], org_id: str,
) -> None:
    for app in await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or []:
        cid = app.get("_key") or app.get("id")
        if not cid or app.get("accessLimit") is None or not gated(app):
            continue
        updates, watch = _owed_full_sync(app, tries)
        if watch:
            watched.append(cid)
            if app.get("status") == AppStatus.QUEUED.value:
                parked.append(cid)
        elif tries.get(cid, 0) == MAX_QUEUED_FULL_SYNCS and app.get("status") == AppStatus.IDLE.value:
            tries[cid] += 1                         # said once
            logger.warning("Still limited after the full syncs queued for it; left to its schedule or a person",
                           extra={"target_connector_id": cid, "tries": MAX_QUEUED_FULL_SYNCS})
        if updates is None:
            continue
        try:
            # Only over the status read above: a sync that started since keeps its status and is judged on the next pass.
            if not await graph_provider.update_node_fields_if_match(
                cid, CollectionNames.APPS.value, updates, {"status": app.get("status")},
            ):
                watched.append(cid)
                continue
            if "status" in updates:
                tries[cid] = tries.get(cid, 0) + 1
                queued.append(cid)
        except Exception as e:
            failed.append(cid)
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="licence_lift",
                                    target_connector_id=cid)


async def queue_limited_full_syncs(
    graph_provider: IGraphDBProvider, logger: logging.Logger, tries: dict[str, int] | None = None,
) -> bool:
    """Queue a full sync for every limited connector that needs one (``_owed_full_sync``), then release the queue.
    ``tries`` counts the full syncs queued per connector across passes. Returns whether nothing is left to watch:
    False while a limited connector is running or queued (it may end still limited) or any write failed, and the
    caller then runs it again. A connector already lifted is not limited any more."""
    tries = {} if tries is None else tries
    queued: list[str] = []
    failed: list[str] = []
    watched: list[str] = []
    parked: list[str] = []          # limited and already QUEUED: an earlier drain may not have published them
    failed_orgs = await for_each_org(
        graph_provider, "licence_lift",
        functools.partial(_queue_org, graph_provider, logger, tries, queued, failed, watched, parked), logger,
        active=True, raise_on_error=True,
    )
    if queued:
        logger.info("Licensed: full syncs owed by limited connectors", extra={"target_connector_ids": ",".join(queued)})
    if queued or parked:
        await drain_queued_syncs(graph_provider, logger)
    return not failed and not failed_orgs and not watched


def _restores(app: dict[str, Any]) -> bool:
    """Whether a limit on this connector goes by itself once licensed: it can sync, no full sync left it limited
    (``sync_runner._note_access_limit_kept``), and its last syncs did not all fail."""
    return (app.get(ConnectorStateKeys.IS_ACTIVE) is True and app.get(ConnectorStateKeys.IS_AUTHENTICATED) is not False
            and app.get(ConnectorStateKeys.ACCESS_LIMIT_KEPT) is not True
            and (app.get(ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW) or 0) < MAIL_AFTER_FAILED_SYNCS)


def connector_states(apps_by_org: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """What the Node notices read: each gated connector's id, org, name, type, creator, limit and sync status, and whether
    its limit goes by itself once licensed."""
    return {"connectors": [
        {"id": app.get("_key") or app.get("id"), "orgId": org_id, "name": app.get("name") or "",
         "type": app.get("type") or "", "createdBy": app.get("createdBy"), "accessLimit": app.get("accessLimit"),
         "status": app.get("status"), "restores": _restores(app)}
        for org_id, apps in apps_by_org.items() for app in apps
        if gated(app) and (app.get("_key") or app.get("id")) and app.get("status") != "DELETING"
    ]}


async def publish_connector_states(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, logger: logging.Logger,
    last: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Writes ``connector_states`` when it changed since ``last``, and returns what is published. Only after every org
    was read: a partial list would tell members their results are complete. A failed read keeps ``last``; a failed write
    returns None, so the next pass writes again."""
    apps_by_org: dict[str, list[dict[str, Any]]] = {}

    async def read(org_id: str) -> None:
        apps_by_org[org_id] = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or []

    try:
        if await for_each_org(graph_provider, "licence_connector_states", read, logger, raise_on_error=True):
            return last
        states = connector_states(apps_by_org)
        if states == last:
            return states
        try:
            stored = await config_service.update_config(LICENCE_CONNECTORS_KEY, lambda _current: states)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="licence_connector_states")
            stored = False
        # A failed write may have landed anyway: forget what was published, so the next pass writes whatever the graph
        # holds then, even if that equals `last`.
        if not stored:
            logger.warning("The connector states for the licence notices could not be stored; retrying next pass")
            return None
        return states
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="licence_connector_states")
        return last


async def limit_gated_connectors(
    graph_provider: IGraphDBProvider, data_store: DataStoreProvider, config_service: ConfigurationService,
    logger: logging.Logger,
) -> bool:
    """When the licence lapses: limit every company-wide connector that copies access (``gated``), by the rule a sync
    start applies (``limit_unlicensed``), so grants the source has since withdrawn stop deciding access now rather than
    at the connector's next sync start. One already limited has only its refreshes run again, so a retry after a
    failed refresh completes it. Returns whether every one was limited."""
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    failed: list[str] = []

    async def _org(org_id: str) -> None:
        apps = [app for app in await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or [] if gated(app)]
        if not apps:
            return
        # Built only for the write and its refreshes, as the startup sweep does; never initialized, so it publishes nothing.
        processor = DataSourceEntitiesProcessor(logger, data_store, config_service)
        processor.org_id = org_id
        for app in apps:
            cid = app.get("_key") or app.get("id")
            try:
                await processor.limit_unlicensed(cid, app)
            except Exception as e:
                failed.append(cid)
                error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="licence_lapse",
                                        target_connector_id=cid)

    failed_orgs = await for_each_org(graph_provider, "licence_lapse", _org, logger, active=True, raise_on_error=True)
    return not failed and not failed_orgs


async def watch_licence(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, logger: logging.Logger,
    interval_s: float = LICENCE_MAX_AGE_SECONDS, data_store: DataStoreProvider | None = None,
) -> None:
    """Every ``interval_s`` (the licence is read at most that often anyway), queue the limited connectors' full syncs
    when the install has become licensed: on the first check after a start, which covers a key entered while this
    process was down, and on every change from unlicensed to licensed. Checks go on while a limited connector is
    still running or queued, or a pass or the licence read failed, so one whose full sync ends with the limit still set
    is queued again. A connector this process limited since the last check (``permission_sync_gate.note_limited``)
    starts the checks again with its tries back: limited while the install stayed licensed (a run that ended after a
    licensed one took over), it is queued too.
    On a change from licensed to unlicensed, with ``data_store``, it limits the gated connectors
    (``limit_gated_connectors``), again on later checks until that pass succeeds. The first check counts as such a
    change: the registry's startup sweep, which ran before this starts, may have read the licence still in force."""
    done = False
    tries: dict[str, int] = {}
    published: dict[str, Any] | None = None
    was_licensed = True   # so an unlicensed first check runs one limiting pass
    lapse_owed = False
    while True:
        limited = take_limited()
        if limited:
            done = False
            for connector_id in limited:
                tries.pop(connector_id, None)
        try:
            if not await permission_sync_licensed(config_service):
                lapse_owed = lapse_owed or was_licensed
                was_licensed = False
                done = False
                tries.clear()
                if lapse_owed and data_store is not None:
                    lapse_owed = not await limit_gated_connectors(graph_provider, data_store, config_service, logger)
            else:
                was_licensed = True
                lapse_owed = False
                if not done:
                    done = await queue_limited_full_syncs(graph_provider, logger, tries)
        except Exception as e:
            done = False
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="licence_lift")
        # After the pass, so a connector it queued is published as such.
        published = await publish_connector_states(config_service, graph_provider, logger, published)
        await asyncio.sleep(interval_s)
