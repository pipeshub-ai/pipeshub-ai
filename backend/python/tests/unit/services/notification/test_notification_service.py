"""Tests for NotificationService."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.notification.notification_service import NotificationService
from app.services.notification.types import NotificationSeverity, NotificationType, NotificationOrigin, NotificationRecipientRole


@pytest.mark.asyncio
async def test_publish_error_sends_expected_document() -> None:
    kafka_service = MagicMock()
    kafka_service.publish_notification = AsyncMock(return_value=True)
    logger = MagicMock()
    svc = NotificationService(kafka_service, logger)

    payload = {
        "connectorId": "conn-1",
        "connectorName": "S3",
        "errorCode": "AccessDenied",
    }

    await svc.publish_notification(
        org_id="507f191e810c19729de860ea",
        origin=NotificationOrigin.CONNECTOR,
        type=NotificationType.CONNECTOR_SYNC_ERROR,
        severity=NotificationSeverity.ERROR,
        title="S3: Bucket access denied",
        message="Bucket access denied",
        payload=payload,
        redirect_link="/connectors",
        recipient_user_ids=["507f1f77bcf86cd799439011"],
        recipient_roles=[],
    )

    kafka_service.publish_notification.assert_awaited_once()
    doc = kafka_service.publish_notification.await_args.args[0]
    assert doc["type"] == NotificationType.CONNECTOR_SYNC_ERROR.value
    assert doc["status"] == "unread"
    assert doc["severity"] == NotificationSeverity.ERROR.value
    assert doc["originService"] == NotificationOrigin.CONNECTOR.value
    assert doc["recipientUserIds"] == ["507f1f77bcf86cd799439011"]
    assert doc["recipientRoles"] == []
    assert doc["orgId"] == "507f191e810c19729de860ea"
    assert doc["title"] == "S3: Bucket access denied"
    assert doc["message"] == "Bucket access denied"
    assert doc["payload"]["connectorId"] == "conn-1"


@pytest.mark.asyncio
async def test_publish_error_warning_type() -> None:
    kafka_service = MagicMock()
    kafka_service.publish_notification = AsyncMock(return_value=True)
    svc = NotificationService(kafka_service, MagicMock())

    await svc.publish_notification(
        org_id="507f191e810c19729de860ea",
        origin=NotificationOrigin.CONNECTOR,
        type=NotificationType.CONNECTOR_WARNING,
        severity=NotificationSeverity.WARNING,
        title="Rate limited",
        message="Rate limited",
        payload={"connectorId": "c", "connectorName": "S3"},
        recipient_user_ids=["507f1f77bcf86cd799439011"],
        recipient_roles=[NotificationRecipientRole.ADMIN],
    )

    doc = kafka_service.publish_notification.await_args.args[0]
    assert doc["severity"] == NotificationSeverity.WARNING.value
    assert doc["type"] == NotificationType.CONNECTOR_WARNING.value
    assert doc["recipientRoles"] == ["admin"]


@pytest.mark.asyncio
async def test_publish_error_swallows_broker_failure() -> None:
    kafka_service = MagicMock()
    kafka_service.publish_notification = AsyncMock(side_effect=RuntimeError("broker down"))
    logger = MagicMock()
    svc = NotificationService(kafka_service, logger)

    await svc.publish_notification(
        org_id="507f191e810c19729de860ea",
        origin=NotificationOrigin.CONNECTOR,
        type=NotificationType.CONNECTOR_SYNC_ERROR,
        severity=NotificationSeverity.ERROR,
        title="oops",
        message="oops",
        payload={"connectorId": "c", "connectorName": "S3"},
        recipient_user_ids=["507f1f77bcf86cd799439011"],
        recipient_roles=[],
    )

    logger.warning.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broker", "expected"),
    [
        (AsyncMock(return_value=True), True),
        (AsyncMock(return_value=False), False),
        (AsyncMock(side_effect=RuntimeError("broker down")), False),
    ],
)
async def test_publish_says_whether_the_broker_took_it(broker: AsyncMock, expected: bool) -> None:
    kafka_service = MagicMock()
    kafka_service.publish_notification = broker
    svc = NotificationService(kafka_service, MagicMock())

    taken = await svc.publish_notification(
        org_id="507f191e810c19729de860ea",
        origin=NotificationOrigin.CONNECTOR,
        type=NotificationType.CONNECTOR_WARNING,
        severity=NotificationSeverity.WARNING,
        title="t",
        message="m",
    )

    assert taken is expected


# --- Signed notifications: the signature covers only "payload", so the whole notification must be inside it. ---

ORG = "507f191e810c19729de860ea"


async def _publish_signed(monkeypatch: pytest.MonkeyPatch, *, details: dict | None) -> dict:
    import json

    from app.core import envelope
    from app.core.org_context import for_org

    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    key = envelope.derive_key("notification-signed-test")
    envelope.configure(None, sign_key=key)
    try:
        kafka_service = MagicMock()
        kafka_service.publish_notification = AsyncMock(return_value=True)
        svc = NotificationService(kafka_service, MagicMock())
        with for_org(ORG, job="test"):
            await svc.publish_notification(
                org_id=ORG,
                origin=NotificationOrigin.CONNECTOR,
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR,
                title="S3: Bucket access denied",
                message="Bucket access denied",
                payload=details,
                recipient_user_ids=["507f1f77bcf86cd799439011"],
            )
            message = kafka_service.publish_notification.await_args.args[0]
            signed = envelope.sign_message("notification", message)
        assert "ctx" in signed, "the notification is signed"
        assert signed["ctx"]["orgId"] == ORG
        assert set(signed) <= {"ctx", "payload", "eventType", "eventId"}, "nothing the consumer reads is left unsigned"
        return json.loads(signed["payload"])
    finally:
        envelope.configure(None, sign_key=None)


@pytest.mark.asyncio
async def test_signed_notification_carries_the_whole_document_inside_the_signed_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    body = await _publish_signed(monkeypatch, details={"connectorId": "conn-1"})

    assert body["orgId"] == ORG
    doc = body["notification"]
    assert doc["orgId"] == ORG
    assert doc["title"] == "S3: Bucket access denied"
    assert doc["recipientUserIds"] == ["507f1f77bcf86cd799439011"]
    assert doc["payload"] == {"connectorId": "conn-1"}


@pytest.mark.asyncio
async def test_a_notification_without_details_is_signed_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # It used to go out unsigned (its "payload" was None), and a consumer enforcing the envelope dropped it.
    body = await _publish_signed(monkeypatch, details=None)

    assert body["notification"]["payload"] is None
    assert body["notification"]["type"] == NotificationType.CONNECTOR_SYNC_ERROR.value


@pytest.mark.asyncio
async def test_with_signing_off_the_document_is_sent_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "false")
    kafka_service = MagicMock()
    kafka_service.publish_notification = AsyncMock(return_value=True)
    svc = NotificationService(kafka_service, MagicMock())
    await svc.publish_notification(
        org_id=ORG, origin=NotificationOrigin.CONNECTOR, type=NotificationType.CONNECTOR_SYNC_ERROR,
        severity=NotificationSeverity.ERROR, title="t", message="m",
    )
    doc = kafka_service.publish_notification.await_args.args[0]
    assert doc["orgId"] == ORG and doc["title"] == "t" and "notification" not in doc


@pytest.mark.asyncio
async def test_a_provider_hold_notice_is_published_in_its_org_and_signed_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    # It was published with no org bound, so with signing on it went out unsigned and was dropped where enforced.
    import json

    from app.core import envelope
    from app.indexing_main import _send_hold_notice

    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    key = envelope.derive_key("hold-notice-test")
    envelope.configure(None, sign_key=key)
    try:
        sent: list[dict] = []

        class Producer:
            async def send_message(self, *, topic: str, message: dict, key: str) -> bool:
                sent.append(envelope.sign_message(topic, message))
                return True

        doc = {"orgId": ORG, "type": "INDEXING_PROVIDER_ON_HOLD", "title": "Model provider on hold", "payload": {"v": 1}}
        assert await _send_hold_notice(Producer(), doc) is True
        assert sent[0]["ctx"]["orgId"] == ORG
        assert json.loads(sent[0]["payload"])["notification"]["title"] == "Model provider on hold"
    finally:
        envelope.configure(None, sign_key=None)


@pytest.mark.asyncio
async def test_a_provider_hold_notice_without_an_org_is_skipped_quietly() -> None:
    from app.indexing_main import _send_hold_notice

    producer = MagicMock()
    producer.send_message = AsyncMock(return_value=True)
    assert await _send_hold_notice(producer, {"orgId": "", "type": "INDEXING_PROVIDER_ON_HOLD"}) is True
    producer.send_message.assert_not_awaited()


def _service() -> tuple[NotificationService, MagicMock]:
    kafka_service = MagicMock()
    kafka_service.publish_notification = AsyncMock(return_value=True)
    return NotificationService(kafka_service, MagicMock()), kafka_service


async def _publish(svc: NotificationService, **extra) -> bool:
    return await svc.publish_notification(
        org_id="507f191e810c19729de860ea",
        origin=NotificationOrigin.AI,
        type=NotificationType.ARTIFACT_SHARED,
        severity=NotificationSeverity.INFO,
        title="Shared",
        message="An artifact",
        recipient_user_ids=["u1"],
        **extra,
    )


@pytest.mark.asyncio
async def test_without_the_new_options_the_document_is_unchanged() -> None:
    svc, kafka = _service()
    assert await _publish(svc) is True
    doc = kafka.publish_notification.await_args.args[0]
    assert "dedupeKey" not in doc and "emailIntent" not in doc


@pytest.mark.asyncio
async def test_dedupe_key_and_email_template_ride_on_the_document() -> None:
    svc, kafka = _service()
    await _publish(svc, dedupe_key="k1", email_template="artifactShared")
    doc = kafka.publish_notification.await_args.args[0]
    assert doc["dedupeKey"] == "k1"
    assert doc["emailIntent"] == {"template": "artifactShared", "title": "Shared", "message": "An artifact"}


@pytest.mark.asyncio
async def test_a_shadow_event_is_not_sent_until_it_is_switched_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED", raising=False)
    svc, kafka = _service()
    assert await _publish(svc, shadow=True) is False
    kafka.publish_notification.assert_not_awaited()
    monkeypatch.setenv("NOTIFICATION_EVENTS_LIVE", "other, ARTIFACT_SHARED")
    assert await _publish(svc, shadow=True) is True


@pytest.mark.asyncio
async def test_the_disabled_list_stops_even_a_live_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTIFICATION_EVENTS_LIVE", "ARTIFACT_SHARED")
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "ARTIFACT_SHARED")
    svc, kafka = _service()
    assert await _publish(svc, shadow=True) is False
    assert await _publish(svc) is False
    kafka.publish_notification.assert_not_awaited()
