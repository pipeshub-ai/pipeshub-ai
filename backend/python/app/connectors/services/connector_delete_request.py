"""Starting a connector's deletion: the part shared by the delete route and the purge of a deleted user."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.services.graph_db.conditions import EQ, IS_NULL, Cond
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Coroutine

# Reads of a status a running sync keeps moving (IDLE, SYNCING, ...) before the request gives up.
_MARK_ATTEMPTS = 5
# Seconds before each new try to clear the mark: a store that failed the request may be back a moment later.
_CLEAR_RETRY_SECONDS = (0.5, 1.0, 2.0)


async def request_connector_delete(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    producer: Any,  # noqa: ANN401 - the messaging producer
    org_id: str,
    connector_id: str,
    instance: dict[str, Any],
    *,
    actor: str,
    logger: logging.Logger,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Marks the connector DELETING, stops its sync and publishes ``<type>.delete``; the sync consumer deletes it.

    The caller has checked who may delete it and whether something still uses it. Returns False, having sent
    nothing, when the connector is already being deleted (or is gone): of concurrent requests only one marks it and
    publishes. Raises when the delete event could not be sent, after clearing the DELETING mark this call set.

    ``recheck`` runs once the connector is marked, from when nobody can be given access to it: what it raises ends the
    request, with the mark cleared and nothing sent. Clearing leaves the connector without a status, whatever it was: a sync
    that was queued is no longer known as queued, and has to be started again. A request cancelled once ``appDisabled`` was
    sent leaves the connector in place with its sync told to stop, which has to be started again as well.
    """
    connector_type = instance.get("type", "")

    # Marked before any event goes out. This service's own consumer runs the deletion and can finish before the
    # caller does, so a later write would hit a node that no longer exists; and a failed write here leaves the
    # connector and its sync untouched.
    deleting_at = get_epoch_timestamp_in_ms()
    try:
        if not await _mark_deleting(graph_provider, connector_id, instance.get("status"), deleting_at):
            logger.info(f"Connector {connector_id} is already being deleted; no second delete is sent")
            return False
        if recheck is not None:
            await recheck()
        try:
            disable_message = {
                "eventType": "appDisabled",
                "payload": {
                    "orgId": org_id,
                    "appGroup": instance.get("appGroup"),
                    "appGroupId": instance.get("appGroupId"),
                    "connectorId": connector_id,
                    "apps": [connector_type.replace(" ", "").lower()],
                    "scope": instance.get("scope"),
                },
                "timestamp": get_epoch_timestamp_in_ms(),
            }
            await producer.send_message(topic="entity-events", message=disable_message)
            logger.info(f"Sent appDisabled event for connector {connector_id}")
        except Exception as e:
            logger.error(
                f"Failed to send appDisabled event for connector {connector_id}: {e}. "
                f"Sync services may continue running. Proceeding with deletion event."
            )
    except BaseException:  # a cancelled request too: until the delete event goes out, nothing would delete the connector
        await _to_its_end(_clear_mark(graph_provider, connector_id, deleting_at, logger))
        raise

    event_type = f"{connector_type.replace(' ', '').lower()}.delete"
    delete_message = {
        "eventType": event_type,
        "payload": {
            "orgId": org_id,
            "connectorId": connector_id,
            "connectorType": connector_type,
            "appGroup": instance.get("appGroup"),
            "appGroupId": instance.get("appGroupId"),
            "scope": instance.get("scope"),
            "previousIsActive": instance.get("isActive", False),
            "initiatedBy": actor,
        },
        "timestamp": get_epoch_timestamp_in_ms(),
    }
    try:
        await producer.send_message(topic="sync-events", message=delete_message, key=connector_id)
    except Exception:
        await _to_its_end(_clear_mark(graph_provider, connector_id, deleting_at, logger))
        raise
    logger.info(f"Published {event_type} deletion event for connector {connector_id}")
    return True


async def _to_its_end(cleanup: Coroutine[Any, Any, None]) -> None:
    """Waits for ``cleanup`` whatever cancels this request meanwhile, then lets the cancel go on. The task group a request
    runs in cancels it again each time it waits, so an unprotected clean-up would never reach the store."""
    task = spawn_in_request(cleanup)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        raise cancelled


async def _clear_mark(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    connector_id: str,
    deleting_at: int,
    logger: logging.Logger,
) -> None:
    """Nothing will delete the connector, so it must not stay DELETING; only the mark this request set is cleared, not a
    newer delete's."""
    for delay in (*_CLEAR_RETRY_SECONDS, None):
        try:
            await graph_provider.update_node_fields_if_match(
                connector_id,
                CollectionNames.APPS.value,
                {"status": None, "updatedAtTimestamp": get_epoch_timestamp_in_ms()},
                {"status": "DELETING", "updatedAtTimestamp": deleting_at},
            )
            return
        except Exception:
            if delay is None:
                logger.exception(f"Could not clear DELETING for connector {connector_id}")
                return
            await asyncio.sleep(delay)


async def _mark_deleting(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    connector_id: str,
    status: object,
    deleting_at: int,
) -> bool:
    """Sets DELETING only while the status is still the one last read (compare and set), so of concurrent requests
    exactly one moves it. A status a sync changed meanwhile is read again; False once it is DELETING or the node
    is gone."""
    apps = CollectionNames.APPS.value
    for _ in range(_MARK_ATTEMPTS):
        if status == APP_STATUS_DELETING:
            return False
        condition = Cond("status", IS_NULL) if status is None else Cond("status", EQ, status)
        updated = await graph_provider.update_nodes_if(
            apps, {connector_id: {"status": APP_STATUS_DELETING, "updatedAtTimestamp": deleting_at}}, [condition],
        )
        if connector_id in updated:
            return True
        current = await graph_provider.get_document(connector_id, apps, raise_on_error=True)
        if current is None:
            return False
        status = current.get("status")
    raise RuntimeError(f"the status of connector {connector_id} kept changing; its delete was not started")
