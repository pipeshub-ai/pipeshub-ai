"""Publish connector errors/warnings to the notification topic/stream (Kafka or Redis)."""

from __future__ import annotations

import os
from typing import Any
from app.services.notification.types import NotificationSeverity, NotificationType, NotificationOrigin, NotificationStatus, NotificationRecipientRole
from app.connectors.services.kafka_service import KafkaService
from app.core.envelope import sign_enabled


# The same switches the Node notification emitter reads, so one setting governs both services.
DISABLED_EVENTS_ENV = "NOTIFICATION_EVENTS_DISABLED"
LIVE_EVENTS_ENV = "NOTIFICATION_EVENTS_LIVE"


def _listed(name: str) -> set[str]:
    return {item.strip() for item in os.environ.get(name, "").split(",") if item.strip()}


def event_is_live(event_type: str, *, shadow: bool) -> bool:
    """False for a type named in NOTIFICATION_EVENTS_DISABLED; a *shadow* type also needs NOTIFICATION_EVENTS_LIVE."""
    if event_type in _listed(DISABLED_EVENTS_ENV):
        return False
    return not shadow or event_type in _listed(LIVE_EVENTS_ENV)


def notification_message(document: dict[str, Any], org_id: str | None) -> dict[str, Any]:
    """What goes on the notification topic for *document*. Signed, a message covers only its ``payload``: with
    ENVELOPE_SIGN on the whole notification goes inside it, where the consumer reads it, so its org, recipients and
    text cannot be changed in transit. With signing off it is the document, as before. Publish it with the
    document's org (*org_id*) bound, so it can be signed."""
    if not sign_enabled():
        return document
    return {"payload": {"notification": document, "orgId": org_id}}


class NotificationService:
    """Builds INotification-shaped payloads and publishes via IMessagingProducer."""

    def __init__(self, kafka_service: KafkaService, logger: Any) -> None:
        self._kafka_service = kafka_service
        self._logger = logger

    async def publish_notification(
        self,
        *,
        org_id: str,
        origin: NotificationOrigin,
        type: NotificationType,
        severity: NotificationSeverity,
        title: str,
        message: str,
        payload: dict[str, Any] | None = None,
        redirect_link: str | None = None,
        recipient_user_ids: list[str] | None = None,
        recipient_roles: list[NotificationRecipientRole] | None = None,
        dedupe_key: str | None = None,
        email_template: str | None = None,
        shadow: bool = False,
    ) -> bool:
        """Publish a user-visible connector notification; returns whether the broker took it.

        *dedupe_key*: a recipient gets one notification per key. *email_template*: an email with the title and message
        goes with it. *shadow*: a new kind that is only logged until NOTIFICATION_EVENTS_LIVE names it.

        Swallows broker errors after logging.
        """
        try:
            if not event_is_live(type.value, shadow=shadow):
                self._logger.info("Notification event not sent (shadow mode or switched off): %s", type.value)
                return False
            document: dict[str, Any] = {
                "orgId": org_id,
                "type": type.value,
                "severity": severity.value,
                "status": NotificationStatus.UNREAD.value,
                "originService": origin.value,
                "title": title,
                "message": message,
                "redirectLink": redirect_link,
                "payload": payload,
                "recipientUserIds": recipient_user_ids or [],
                "recipientRoles": [role.value for role in recipient_roles] if recipient_roles else [],
                "isDeleted": False,
            }
            if dedupe_key:
                document["dedupeKey"] = dedupe_key
            if email_template:
                document["emailIntent"] = {"template": email_template, "title": title, "message": message}
            return await self._kafka_service.publish_notification(notification_message(document, org_id)) is True
        except Exception as exc:  # noqa: BLE001 — must not break connector sync
            self._logger.warning(
                "Failed to publish connector notification: \n Title: %s \n type: %s",
                title,
                type.value,
                exc_info=True,
            )
            return False
