"""Tells a connector's owner that someone else switched it on or off."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.services.notification.notification_service import event_is_live
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)

logger = logging.getLogger(__name__)

# The toggle is already done; Node's own timeout is 60 s, so a slow broker must not hold the answer past it.
_NOTICE_TIMEOUT_S = 10.0


async def tell_owner_of_toggle(
    container: Any,  # noqa: ANN401 - the app container
    instance: dict[str, Any],
    *,
    connector_id: str,
    actor_id: str,
    org_id: str | None,
    toggle_type: str,
    enabled: bool,
) -> None:
    """Never raises: the toggle is already done."""
    try:
        owner = instance.get("createdBy")
        kind = NotificationType.CONNECTOR_TOGGLED_BY_ADMIN
        if not org_id or not owner or owner == actor_id or not event_is_live(kind.value, shadow=False):
            return
        what = "sync" if toggle_type == "sync" else "agent access"
        state = "on" if enabled else "off"
        name = instance.get("name") or instance.get("type") or "Your connector"
        await asyncio.wait_for(
            container.connector_notification_service().publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=kind,
                severity=NotificationSeverity.INFO,
                title=f"{name}: {what} turned {state}",
                message=f"An admin turned {what} {state} for your connector {name}.",
                redirect_link=f"workspace/connectors/{instance.get('scope')}/?connectorType={instance.get('type')}",
                payload={"connectorId": connector_id},
                recipient_user_ids=[owner],
            ),
            timeout=_NOTICE_TIMEOUT_S,
        )
    except Exception:
        logger.warning("Could not tell a connector's owner about a toggle", exc_info=True)
