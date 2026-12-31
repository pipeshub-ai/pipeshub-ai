"""Notices for a deleted shared artifact and for a connector switched by someone else."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services.toggle_notice import tell_owner_of_toggle
from app.services.artifact_registry.sharing import ArtifactSharingService

ACTOR = SimpleNamespace(org_id="org-1", user_id="owner")


def _container() -> tuple[MagicMock, AsyncMock]:
    service = MagicMock()
    service.publish_notification = AsyncMock()
    container = MagicMock()
    container.connector_notification_service.return_value = service
    return container, service.publish_notification


async def _toggle(container: MagicMock, actor_id: str) -> None:
    await tell_owner_of_toggle(
        container, {"createdBy": "owner", "name": "Drive"},
        connector_id="c-1", actor_id=actor_id, org_id="org-1", toggle_type="sync", enabled=False,
    )


@pytest.mark.asyncio
async def test_owner_hears_only_of_someone_elses_toggle_and_only_unless_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    container, publish = _container()
    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "CONNECTOR_TOGGLED_BY_ADMIN")
    await _toggle(container, "admin")
    publish.assert_not_awaited()

    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED")
    await _toggle(container, "owner")
    publish.assert_not_awaited()
    await _toggle(container, "admin")
    assert publish.await_args.kwargs["recipient_user_ids"] == ["owner"]
    assert publish.await_args.kwargs["payload"] == {"connectorId": "c-1"}

    publish.side_effect = RuntimeError("down")
    await _toggle(container, "admin")

@pytest.mark.asyncio
async def test_a_broker_that_never_answers_does_not_hold_the_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.connectors.services import toggle_notice

    container, publish = _container()
    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED", raising=False)
    monkeypatch.setattr(toggle_notice, "_NOTICE_TIMEOUT_S", 0.01)
    publish.side_effect = lambda **_: asyncio.sleep(5)
    await _toggle(container, "admin")
    publish.assert_called_once()



@pytest.mark.asyncio
async def test_artifact_audience_is_read_unless_switched_off_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ArtifactSharingService(MagicMock(get_nodes_by_field_in=AsyncMock(return_value=[])), MagicMock())
    service._authorize = AsyncMock(return_value=("report", 1))
    service._members = AsyncMock(return_value=[{"userId": "owner"}, {"userId": "reader"}])

    monkeypatch.delenv("NOTIFICATION_EVENTS_LIVE", raising=False)
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "ARTIFACT_DELETED")
    assert await service.audience_before_delete(ACTOR, "a1") == {}
    service._members.assert_not_awaited()

    monkeypatch.delenv("NOTIFICATION_EVENTS_DISABLED")
    assert await service.audience_before_delete(ACTOR, "a1") == {"report": ["reader"]}

    service._members.side_effect = RuntimeError("down")
    assert await service.audience_before_delete(ACTOR, "a1") == {}
