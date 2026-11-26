"""What the ``reason`` of a userDeleted event adds to the deactivation, and the userPurged dispatch."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.messaging.kafka.handlers import entity
from app.services.principal_lifecycle.user_transfer import TransferResult


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "disable_personal_connectors": AsyncMock(return_value=1),
        "delete_user_everywhere": AsyncMock(return_value=0),
        "org_connector_ids": AsyncMock(return_value=["c1"]),
        "transfer_user_ownership": AsyncMock(return_value=TransferResult(heir_key="hk", kbs=1)),
        "transfer_skill_author": AsyncMock(return_value=(1, 0)),
        "erase_skill_author": AsyncMock(return_value=(0, 0)),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(entity, name, mock)
    return mocks


def _service() -> entity.EntityEventService:
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk", "email": "u1@test.local"})
    container = MagicMock()
    store = container.config_service.return_value
    store.list_keys_in_directory = AsyncMock(return_value=[])
    store.get_raw_service.return_value = store
    container.messaging_producer = AsyncMock()
    svc = entity.EntityEventService(logger=MagicMock(), graph_provider=graph, app_container=container)
    for step in ("_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        setattr(svc, step, AsyncMock())
    return svc


def _event(**extra: object) -> dict:
    return {"orgId": "org-1", "userId": "u1", "email": "u1@test.local", **extra}


async def test_no_reason_keeps_legacy_behaviour(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event()) is True
    steps["erase_skill_author"].assert_awaited_once()
    for name in ("disable_personal_connectors", "delete_user_everywhere", "transfer_user_ownership"):
        steps[name].assert_not_called()


async def test_suspend_disables_connectors_without_transfer(steps: dict[str, AsyncMock]) -> None:
    svc = _service()
    assert await svc._handle_user_deleted(_event(reason="suspend")) is True
    steps["disable_personal_connectors"].assert_awaited_once()
    for name in ("delete_user_everywhere", "transfer_user_ownership", "erase_skill_author"):
        steps[name].assert_not_called()
    svc._remove_personal_toolsets.assert_awaited_once()


async def test_org_deleted_reason_skips_all_new_steps(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="orgDeleted", heirUserId="admin1")) is True
    steps["erase_skill_author"].assert_awaited_once()
    for name in ("disable_personal_connectors", "delete_user_everywhere", "transfer_user_ownership"):
        steps[name].assert_not_called()


async def test_delete_transfers_with_heir(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1")) is True
    steps["disable_personal_connectors"].assert_awaited_once()
    steps["delete_user_everywhere"].assert_awaited_once()
    assert steps["delete_user_everywhere"].await_args.args[1:] == (["c1"], "u1")
    assert steps["transfer_user_ownership"].await_args.kwargs == {"user_key": "uk", "user_id": "u1", "heir_user_id": "admin1"}
    assert steps["transfer_skill_author"].await_args.args[1:] == ("org-1", ["uk", "u1"], "hk")
    steps["erase_skill_author"].assert_not_called()


async def test_delete_without_heir_erases_skills(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="delete", heirUserId=None)) is True
    steps["erase_skill_author"].assert_awaited_once()
    steps["delete_user_everywhere"].assert_awaited_once()
    steps["transfer_user_ownership"].assert_not_called()


async def test_failed_transfer_raises_for_redelivery(steps: dict[str, AsyncMock]) -> None:
    steps["transfer_user_ownership"].side_effect = RuntimeError("graph down")
    with pytest.raises(RuntimeError):
        await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))


async def test_user_purged_dispatches_to_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    purge = AsyncMock(return_value={"state": "done", "counts": {}})
    monkeypatch.setattr(entity, "purge_user", purge)
    monkeypatch.setattr("app.modules.transformers.blob_storage.BlobStorage", MagicMock())
    svc = _service()
    assert await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False)) is True
    args, kwargs = purge.await_args
    assert args[1:] == ("org-1", "u1", "uk", "admin1") and kwargs == {"dry_run": False}
    await svc.process_event("userPurged", _event(heirUserId=None, deletedAt=1))
    assert purge.await_args.kwargs == {"dry_run": True}
