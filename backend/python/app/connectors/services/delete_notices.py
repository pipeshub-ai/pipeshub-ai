"""What a connector delete tells people, in the notification bell.

* Done: to whoever asked for the delete, once its storage release cleared, only when the delete took longer than
  ``DONE_AFTER_MS`` or needed a retry. A quick delete is visible on the page already.
* Taking longer: to whoever asked and to the org's admins, once, when the storage release fails for the
  ``STUCK_AT_ATTEMPTS``-th time. It keeps being retried.
* Failed and put back: to whoever asked, when the delete failed before any data went and the connector is back.

The connector's name, type, scope and who asked are recorded on the storage-release intent (``intent_fields``),
since the app row is gone when the release finishes. A knowledge base records none of them and gets no notice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.services.connector_intents import owner_of
from app.core.org_context import for_org
from app.services.notification.notification_service import NotificationService
from app.services.notification.types import (
    NotificationOrigin,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.services.kafka_service import KafkaService

DONE_AFTER_MS = 2 * 60 * 1000
STUCK_AT_ATTEMPTS = 3
#: Kept from the first request through later ones (``ConnectorIntentStore(keep_first=...)``).
INTENT_FIELDS = ("initiatedBy", "connectorName", "connectorType", "scope", "createdBy", "deleteStartedAt")


def intent_fields(app: dict[str, Any] | None, initiated_by: str | None) -> dict[str, Any]:
    """What the notices need once the app row is gone, recorded on the storage-release intent. Empty for an app that is
    already gone (a redelivery): the first request's fields are kept."""
    if not app:
        return {}
    return {
        "initiatedBy": initiated_by,
        "connectorName": app.get("name"),
        "connectorType": app.get("type"),
        "scope": app.get("scope"),
        "createdBy": app.get("createdBy"),  # whose folder holds the pushed files (event_service, remove_mirror)
        "deleteStartedAt": get_epoch_timestamp_in_ms(),
    }


class DeleteNotices:
    """Never raises: a notice that cannot be sent is logged by ``NotificationService``."""

    def __init__(self, kafka_service: KafkaService, logger: Logger) -> None:
        self._service = NotificationService(kafka_service, logger)

    async def removed(self, intent: dict[str, Any], now_ms: int) -> None:
        """The storage release of ``intent`` completed and its intent cleared."""
        user = intent.get("initiatedBy")
        if not user or not intent.get("connectorType"):
            return
        took_ms = now_ms - int(intent.get("deleteStartedAt") or intent.get("requestedAt") or now_ms)
        if not intent.get("attempts") and took_ms <= DONE_AFTER_MS:
            return
        name = _name(intent)
        await self._send(
            intent, NotificationType.CONNECTOR_SUCCESS, NotificationSeverity.SUCCESS,
            f"{name} removed", f"{name}, its records and its stored files are deleted.",
            users=[user],
        )

    async def rescheduled(self, intent: dict[str, Any]) -> None:
        """A failed attempt was counted on ``intent``, which still holds the count from before it."""
        # shortcut: a newer delete request restarts the count (it gets its own grace, by design), so a removal that
        # is requested again after its third failure can send this notice once more; store a sent flag if that matters.
        if int(intent.get("attempts") or 0) + 1 != STUCK_AT_ATTEMPTS or not intent.get("connectorType"):
            return
        name = _name(intent)
        user = intent.get("initiatedBy")
        await self._send(
            intent, NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING,
            f"Removing {name} is taking longer than expected",
            f"Part of {name}'s data could not be deleted yet. PipesHub keeps retrying automatically; "
            "nothing needs to be done.",
            users=[user] if user else [], roles=[NotificationRecipientRole.ADMIN],
        )

    async def reverted(
        self, org_id: str, app: dict[str, Any] | None, initiated_by: str | None, *, dedupe_key: str | None = None,
    ) -> None:
        """The delete failed before any data went, and the connector is back as it was."""
        if not initiated_by or not app:
            return
        intent = {"orgId": org_id, **intent_fields(app, initiated_by)}
        name = _name(intent)
        await self._send(
            intent, NotificationType.CONNECTOR_WARNING, NotificationSeverity.ERROR,
            f"{name} could not be removed",
            f"Removing {name} failed and it was put back as it was. Try removing it again.",
            users=[initiated_by], dedupe_key=dedupe_key,
        )

    async def _send(
        self, intent: dict[str, Any], type_: NotificationType, severity: NotificationSeverity, title: str, message: str,
        *, users: list[str], roles: list[NotificationRecipientRole] | None = None, dedupe_key: str | None = None,
    ) -> None:
        org_id = str(owner_of(intent) or "")
        if not org_id:
            return
        with for_org(org_id, job="connector_delete_notice"):
            await self._service.publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=type_,
                severity=severity,
                title=title,
                message=message,
                redirect_link=f"workspace/connectors/{intent.get('scope')}/?connectorType={intent.get('connectorType')}",
                recipient_user_ids=users,
                recipient_roles=roles,
                dedupe_key=dedupe_key,
            )


def _name(intent: dict[str, Any]) -> str:
    return str(intent.get("connectorName") or intent.get("connectorType") or "Connector")
