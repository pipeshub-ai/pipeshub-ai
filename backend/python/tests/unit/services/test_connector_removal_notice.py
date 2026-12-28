"""The notice sent when a connector is removed."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app import edition_config
from app.connectors.services.removal_notice import removal_audience, tell_of_removal

INSTANCE = {"createdBy": "owner", "name": "Drive", "type": "Drive"}


async def _audience(actor_id: str | None) -> list[str]:
    return await removal_audience(MagicMock(), INSTANCE, "c1", actor_id=actor_id)


@pytest.mark.asyncio
async def test_owner_and_shared_users_are_told_except_the_deleter(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(return_value=["reader", "owner"])
    monkeypatch.setattr(edition_config, "connector_share_user_ids", lookup, raising=False)

    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "CONNECTOR_DELETED")
    assert await _audience("admin") == []
    lookup.assert_not_awaited()

    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED")
    assert await _audience("admin") == ["owner", "reader"]
    assert await _audience("owner") == ["reader"]
    assert await _audience(None) == ["owner", "reader"]  # nobody knows who asked

    lookup.side_effect = RuntimeError("down")
    assert await _audience("admin") == ["owner"]


@pytest.mark.asyncio
async def test_a_notice_that_cannot_be_sent_never_raises() -> None:
    publish = AsyncMock()
    container = MagicMock()
    container.connector_notification_service.return_value.publish_notification = publish

    await tell_of_removal(container, INSTANCE, [], org_id="o1", connector_id="c1")
    publish.assert_not_awaited()

    await tell_of_removal(container, INSTANCE, ["owner"], org_id="o1", connector_id="c1")
    assert publish.await_args.kwargs["email_template"] == "connectorRemoved"

    publish.side_effect = RuntimeError("down")
    await tell_of_removal(container, INSTANCE, ["owner"], org_id="o1", connector_id="c1")
