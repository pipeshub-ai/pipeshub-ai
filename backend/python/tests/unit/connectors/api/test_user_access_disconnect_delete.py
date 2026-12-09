"""A per-user disconnect deletes the records only the leaving user could read, and revokes their own sign-in."""

import asyncio
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.connectors.api import user_access_router as routes


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1"}
    request.app.container.config_service.return_value = AsyncMock()
    request.app.container.data_store = AsyncMock(return_value=MagicMock())
    return request


def _graph(held: list[str], ungranted: list[str]) -> AsyncMock:
    gp = AsyncMock()
    gp.get_user_granted_records = AsyncMock(return_value=[{"id": r} for r in held])
    gp.get_records_without_grants = AsyncMock(return_value=ungranted)
    return gp


async def _disconnect(gp: AsyncMock, *, switches: dict, order: list[str] | None = None, processor: MagicMock | None = None) -> tuple:
    order = order if order is not None else []
    gp.get_user_granted_records.side_effect = (
        lambda *a, **k: order.append("read") or [{"id": r} for r in gp._held]
    )
    withdraw = AsyncMock(side_effect=lambda *a, **k: order.append("withdraw"))
    revoke = AsyncMock(side_effect=lambda *a, **k: order.append("revoke"))
    delete = AsyncMock(side_effect=lambda *a, **k: order.append("delete_connection") or True)
    processor = processor or MagicMock(on_records_deleted_cascade=AsyncMock(return_value={"success": True}))
    with (
        patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})),
        patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1", "email": "a@b.c"})),
        patch.object(routes, "delete_connection", new=delete),
        patch.object(routes, "delete_config_confirmed", new=AsyncMock(return_value=True)),
        patch.object(routes, "mark_removed", new=AsyncMock()),
        patch.object(routes, "_drop_links", new=AsyncMock()),
        patch.object(routes, "_withdraw", new=withdraw),
        patch.object(routes, "revoke_user_connection_grant", new=revoke),
        patch.object(routes, "get_connection", new=AsyncMock(return_value=MagicMock())),
        patch.object(routes, "load_switches", new=AsyncMock(return_value=switches)),
        patch.object(routes, "build_processor", new=AsyncMock(return_value=processor)),
        patch.object(routes, "current_org_id", return_value="o1"),
    ):
        await routes.disconnect_my_account("c1", _request(), graph_provider=gp)
        await asyncio.gather(*list(routes._BACKGROUND))
    return processor, order, revoke


LIVE = {"enabled": True, "dryRun": False}


@pytest.mark.asyncio
async def test_remove_reads_grants_before_withdraw_and_revokes_before_deleting_connection() -> None:
    gp = _graph([], [])
    gp._held = ["r1"]
    _, order, revoke = await _disconnect(gp, switches=LIVE)
    assert order.index("read") < order.index("withdraw")
    assert order.index("revoke") < order.index("delete_connection")
    revoke.assert_awaited_once_with(ANY, "c1", ANY, ANY)


@pytest.mark.asyncio
async def test_remove_deletes_only_ungranted_records() -> None:
    gp = _graph([], ["r1"])
    gp._held = ["r1", "r2"]
    processor, _, _ = await _disconnect(gp, switches=LIVE)
    gp.get_records_without_grants.assert_awaited_once_with("c1", ["r1", "r2"])
    processor.on_records_deleted_cascade.assert_awaited_once()
    call = processor.on_records_deleted_cascade.await_args
    assert call.args[:2] == (["r1"], "c1") and call.kwargs["cascade_children"] is False


@pytest.mark.asyncio
async def test_remove_dry_run_deletes_nothing() -> None:
    gp = _graph([], ["r1"])
    gp._held = ["r1"]
    processor, _, _ = await _disconnect(gp, switches={"enabled": True, "dryRun": True})
    gp.get_records_without_grants.assert_awaited_once()
    processor.on_records_deleted_cascade.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_read_failure_still_disconnects() -> None:
    gp = _graph([], ["r1"])
    gp.get_user_granted_records = AsyncMock(side_effect=RuntimeError("db down"))
    withdraw = AsyncMock()
    with (
        patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})),
        patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1", "email": "a@b.c"})),
        patch.object(routes, "delete_connection", new=AsyncMock(return_value=True)),
        patch.object(routes, "delete_config_confirmed", new=AsyncMock(return_value=True)),
        patch.object(routes, "mark_removed", new=AsyncMock()),
        patch.object(routes, "_drop_links", new=AsyncMock()),
        patch.object(routes, "_withdraw", new=withdraw),
        patch.object(routes, "revoke_user_connection_grant", new=AsyncMock()),
        patch.object(routes, "get_connection", new=AsyncMock(return_value=None)),
    ):
        result = await routes.disconnect_my_account("c1", _request(), graph_provider=gp)
    assert result["connected"] is False
    withdraw.assert_awaited_once()
    assert not routes._BACKGROUND
    gp.get_records_without_grants.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_with_the_setting_off_deletes_nothing() -> None:
    gp = _graph([], ["r1"])
    gp._held = ["r1"]
    processor, _, _ = await _disconnect(gp, switches={"enabled": False, "dryRun": False})
    gp.get_records_without_grants.assert_not_awaited()
    processor.on_records_deleted_cascade.assert_not_awaited()
