"""Tells a connector's owner, and the people it is shared with, that it is being removed."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.config.constants.arangodb import Connectors
from app.services.notification.notification_service import event_is_live
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)

logger = logging.getLogger(__name__)

# The delete is already under way; a slow broker must not hold its answer.
_NOTICE_TIMEOUT_S = 10.0

_KIND = NotificationType.CONNECTOR_DELETED


async def removal_audience(
    graph_provider: Any,  # noqa: ANN401 - the graph provider of the edition
    instance: dict[str, Any],
    connector_id: str,
    *,
    actor_id: str | None,
) -> list[str]:
    """Who to tell, read before the delete starts. ``actor_id``: who asked for it, None when nobody knows. Never raises,
    and reads nothing while the notice is off."""
    if not event_is_live(_KIND.value, shadow=False) or instance.get("type") == Connectors.KNOWLEDGE_BASE.value:
        return []
    users = [instance.get("createdBy")]
    try:
        from app import edition_config

        lookup = getattr(edition_config, "connector_share_user_ids", None)
        if lookup is not None:
            users += await lookup(graph_provider, connector_id)
    except Exception:
        logger.warning("Could not read who connector %s is shared with", connector_id, exc_info=True)
    # The person deleting it already knows.
    return [user for user in dict.fromkeys(users) if user and user != actor_id]


async def tell_of_removal(
    container: Any,  # noqa: ANN401 - the app container
    instance: dict[str, Any],
    recipients: list[str],
    *,
    org_id: str,
    connector_id: str,
) -> None:
    """Never raises: the delete is already under way."""
    if not recipients:
        return
    try:
        name = instance.get("name") or instance.get("type") or "A connector"
        await asyncio.wait_for(
            container.connector_notification_service().publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=_KIND,
                severity=NotificationSeverity.WARNING,
                title=f"{name} is being removed",
                message=f"The connector {name} is being removed, so its data is no longer available.",
                payload={"connectorId": connector_id},
                recipient_user_ids=recipients,
                dedupe_key=f"{_KIND.value}:{connector_id}",
                email_template="connectorRemoved",
            ),
            timeout=_NOTICE_TIMEOUT_S,
        )
    except Exception:
        logger.warning("Could not notify the users of a removed connector", exc_info=True)
