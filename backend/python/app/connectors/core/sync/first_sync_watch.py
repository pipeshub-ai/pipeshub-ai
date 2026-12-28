"""Tell people when a newly connected source is ready to search.

A connector's first sync sets ``awaitingFirstSync`` (``sync_runner``). Reading
the source ends long before indexing does, so readiness is checked here, once
a minute: the first successful sync has ended and none of the connector's
records is still waiting or in progress. The flag is cleared with a
compare-and-set, so with several connector processes exactly one sends the
notice. Until then, search and chat tell people results may be incomplete.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    AccessLimit,
    AppStatus,
    CollectionNames,
    ProgressStatus,
)
from app.connectors.core.base.connector.connector_service import (
    DEFAULT_CONNECTOR_NOTIFICATION_LINK,
)
from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.connectors.core.sync.sync_progress import parse_json_field
from app.core.org_jobs import for_each_org
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.notification.notification_service import NotificationService

CHECK_INTERVAL_S = 60.0

_NOT_YET_INDEXED = [
    ProgressStatus.NOT_STARTED.value,
    ProgressStatus.QUEUED.value,
    ProgressStatus.PAUSED.value,
    ProgressStatus.IN_PROGRESS.value,
]


async def watch_first_syncs_forever(
    graph_provider: IGraphDBProvider, notification_service: "NotificationService | None", logger: logging.Logger
) -> None:
    while True:
        try:
            await check_first_syncs(graph_provider, notification_service, logger)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"First-sync readiness check failed: {e}")
        await asyncio.sleep(CHECK_INTERVAL_S)


async def check_first_syncs(
    graph_provider: IGraphDBProvider, notification_service: "NotificationService | None", logger: logging.Logger
) -> list[str]:
    """Mark ready, and announce, every connector whose first sync is now searchable; their ids."""
    ready: list[str] = []

    async def check_org(org_id: str) -> None:
        for app in (await graph_provider.get_org_apps(org_id)) or []:
            if not app.get(ConnectorStateKeys.AWAITING_FIRST_SYNC):
                continue
            connector_id = app.get("_key") or app.get("id")
            if connector_id and await _mark_ready(graph_provider, notification_service, logger, org_id, connector_id, app):
                ready.append(connector_id)

    # Each org under its own context: the watch starts with none, and a store that reads one org at a
    # time (PostgreSQL) refuses every read without one.
    await for_each_org(graph_provider, "first_sync_watch", check_org, logger, active=True)
    return ready


async def _creator_reaches(graph_provider: IGraphDBProvider, org_id: str, connector_id: str, app: dict[str, Any]) -> bool:
    """Whether the creator can open the content of a connector limited to them. One first synced without a licence never
    linked anyone, so its content is hidden from its creator too. Any other connector: True, as nothing is limited. Raises when the
    store cannot answer: that is not "cannot open it"."""
    if app.get("accessLimit") != AccessLimit.CREATOR.value:
        return True
    creator = await graph_provider.get_user_by_user_id(str(app.get("createdBy") or ""), raise_on_error=True, org_id=org_id)
    creator_key = (creator or {}).get("_key") or (creator or {}).get("id")
    if not creator_key:
        return False
    return any(connector_id in (a.get("_key"), a.get("id")) for a in await graph_provider.get_gated_apps(creator_key, org_id))


async def _mark_ready(
    graph_provider: IGraphDBProvider,
    notification_service: "NotificationService | None",
    logger: logging.Logger,
    org_id: str,
    connector_id: str,
    app: dict[str, Any],
) -> bool:
    if not app.get("isActive") or app.get("status") not in (None, AppStatus.IDLE.value):
        return False
    # A partial run counts once no full sync is owed for it. One still owed (a clean-up that failed, a part to read
    # again) runs on its own and is judged then; a source that skips the same part on every run owes none, and
    # waiting for a clean run would leave it "still being set up" for good.
    outcome = app.get(ConnectorStateKeys.LAST_SYNC_OUTCOME)
    settled_partial = outcome == SyncRunOutcome.PARTIAL.value and not app.get(ConnectorStateKeys.PENDING_FULL_SYNC)
    if outcome != SyncRunOutcome.SUCCEEDED.value and not settled_partial:
        return False
    # A client pushes this source's files and has pushed none: still being set up, and nothing to announce.
    if (parse_json_field(app.get(ConnectorStateKeys.LAST_SYNC_SUMMARY)) or {}).get(ConnectorStateKeys.NOTHING_SENT_YET):
        return False
    pending = await graph_provider.count_connector_records_by_status(connector_id, _NOT_YET_INDEXED)
    if sum(pending.values()):
        return False
    reachable = await _creator_reaches(graph_provider, org_id, connector_id, app)  # before the claim: a failed read is tried again
    claimed = await graph_provider.update_node_fields_if_match(
        connector_id,
        CollectionNames.APPS.value,
        {ConnectorStateKeys.AWAITING_FIRST_SYNC: False, ConnectorStateKeys.READY_AT: get_epoch_timestamp_in_ms()},
        {ConnectorStateKeys.AWAITING_FIRST_SYNC: True},
    )
    if not claimed:
        return False
    searchable = (
        await graph_provider.count_connector_records_by_status(connector_id, [ProgressStatus.COMPLETED.value])
    ).get(ProgressStatus.COMPLETED.value, 0)
    logger.info(f"Connector {connector_id} finished its first sync: {searchable} record(s) searchable")
    # A limited connector is searchable for its creator only (``AccessLimit.CREATOR``).
    told = [app.get("createdBy"), None if app.get("accessLimit") == AccessLimit.CREATOR.value else app.get("lastSyncedBy")]
    recipients = [uid for uid in dict.fromkeys(told) if uid]
    if notification_service is None or not recipients:
        return True
    hidden = bool(searchable) and not reachable
    name = app.get("name") or app.get("type") or "Your connector"
    connector_type = app.get("type") or ""
    sent = await notification_service.publish_notification(
        org_id=org_id,
        origin=NotificationOrigin.CONNECTOR,
        type=NotificationType.CONNECTOR_SUCCESS,
        severity=NotificationSeverity.SUCCESS,
        title=f"{name} finished its first sync" if hidden else f"{name} is ready",
        message=(
            f"{searchable:,} items from {name} are indexed, but nobody can see them yet: copying who may see them "
            "from the source needs a license key. Add one, then run a full sync."
            if hidden
            else f"{searchable:,} items from {name} are now searchable."
            if searchable
            else f"{name} finished its first sync. It found nothing to make searchable."
        ),
        payload={"kind": "connector_ready", "connectorId": connector_id, "searchable": 0 if hidden else searchable},
        redirect_link=(
            DEFAULT_CONNECTOR_NOTIFICATION_LINK
            + f"{app.get('scope') or 'team'}/?connectorType={connector_type}"
        ),
        recipient_user_ids=recipients,
    )
    if not sent:
        # Give the claim back so the next pass tries again; the chat note keys off it too.
        await graph_provider.update_node_fields_if_match(
            connector_id,
            CollectionNames.APPS.value,
            {ConnectorStateKeys.AWAITING_FIRST_SYNC: True, ConnectorStateKeys.READY_AT: None},
            {ConnectorStateKeys.AWAITING_FIRST_SYNC: False},
        )
        return False
    return True
