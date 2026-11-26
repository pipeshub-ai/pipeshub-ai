"""Starting a connector's deletion: the part shared by the delete route and the purge of a deleted user."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

if TYPE_CHECKING:
    import logging


async def request_connector_delete(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    producer: Any,  # noqa: ANN401 - the messaging producer
    org_id: str,
    connector_id: str,
    instance: dict[str, Any],
    *,
    actor: str,
    logger: logging.Logger,
) -> None:
    """Marks the connector DELETING, stops its sync and publishes ``<type>.delete``; the sync consumer deletes it.

    The caller has checked who may delete it and whether something still uses it. Raises when the delete event
    could not be sent, after clearing the DELETING mark this call set.
    """
    connector_type = instance.get("type", "")

    # Marked before any event goes out. This service's own consumer runs the deletion and can finish before the
    # caller does, so a later write would hit a node that no longer exists; and a failed write here leaves the
    # connector and its sync untouched.
    deleting_at = get_epoch_timestamp_in_ms()
    await graph_provider.update_node(
        connector_id,
        CollectionNames.APPS.value,
        {"status": "DELETING", "updatedAtTimestamp": deleting_at},
    )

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
        logger.info(f"✅ Sent appDisabled event for connector {connector_id}")
    except Exception as e:
        logger.error(
            f"❌ Failed to send appDisabled event for connector {connector_id}: {e}. "
            f"Sync services may continue running. Proceeding with deletion event."
        )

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
        # Nothing will delete it, so it must not stay in DELETING; but only clear the mark this call set, not a
        # newer delete's.
        try:
            await graph_provider.update_node_fields_if_match(
                connector_id,
                CollectionNames.APPS.value,
                {"status": None, "updatedAtTimestamp": get_epoch_timestamp_in_ms()},
                {"status": "DELETING", "updatedAtTimestamp": deleting_at},
            )
        except Exception:
            logger.exception(f"Could not clear DELETING for connector {connector_id}")
        raise
    logger.info(f"✅ Published {event_type} deletion event for connector {connector_id}")
