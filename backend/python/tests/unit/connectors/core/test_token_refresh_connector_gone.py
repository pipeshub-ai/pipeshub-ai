"""A token refresh never recreates the config of a connector that was deleted or is being deleted."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.token_service.oauth_service import OAuthToken
from app.connectors.core.base.token_service.token_refresh_service import (
    ConnectorGoneError,
    CredentialRemovedError,
    TokenRefreshService,
)
from tests.support.config_double import bridge_cas

MODULE = "app.connectors.core.base.token_service.token_refresh_service"
KEY = "/services/connectors/c1/config"
SAVED = {"auth": {"clientId": "cid"}, "credentials": {"access_token": "at-old", "refresh_token": "rt-old"}}


def _token() -> OAuthToken:
    return OAuthToken(access_token="at-new", refresh_token="rt-new", expires_in=3600)


def _service(saved: dict | None = None, apps: list | None = None) -> TokenRefreshService:
    kv = MagicMock()
    kv.get_config = AsyncMock(return_value=saved)
    kv.set_config = AsyncMock(return_value=True)
    kv.delete_config = AsyncMock(return_value=True)
    bridge_cas(kv)  # the save is a compare-and-set (update_config), through set_config
    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=list(apps) if apps is not None else None, return_value={"id": "c1"})
    return TokenRefreshService(kv, graph)


class TestGuardedPersist:
    @pytest.mark.asyncio
    async def test_persist_refuses_when_config_missing(self) -> None:
        svc = _service(saved=None)

        with pytest.raises(CredentialRemovedError):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        svc.configuration_service.set_config.assert_not_awaited()
        read = svc.configuration_service.get_config.await_args  # read fresh, and a failed read raises
        assert read.args[0] == KEY and read.kwargs["use_cache"] is False and read.kwargs["raise_on_error"] is True

    @pytest.mark.parametrize("app", [None, {"id": "c1", "status": "DELETING"}], ids=["gone", "deleting"])
    @pytest.mark.asyncio
    async def test_persist_refuses_when_app_deleting_or_gone(self, app: dict | None) -> None:
        svc = _service(saved=dict(SAVED), apps=[app])

        with pytest.raises(ConnectorGoneError):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        svc.configuration_service.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_persist_compensates_when_deleted_during_write(self) -> None:
        svc = _service(saved=dict(SAVED), apps=[{"id": "c1"}, None, None])

        with pytest.raises(ConnectorGoneError):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        svc.configuration_service.set_config.assert_awaited_once()
        svc.configuration_service.delete_config.assert_awaited_once_with(KEY)

    @pytest.mark.asyncio
    async def test_persist_keeps_the_config_of_a_connector_still_deleting(self) -> None:
        # The delete may revert: the connector then needs its whole config, and the new token in it.
        deleting = {"id": "c1", "status": "DELETING"}
        svc = _service(saved=dict(SAVED), apps=[{"id": "c1"}, deleting, deleting])

        with pytest.raises(ConnectorGoneError):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        stored = svc.configuration_service.set_config.await_args.args[1]
        assert stored["auth"] == SAVED["auth"] and stored["credentials"]["refresh_token"] == "rt-new"
        svc.configuration_service.delete_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_persist_saves_into_a_live_connector(self) -> None:
        svc = _service(saved=dict(SAVED))

        await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        stored = svc.configuration_service.set_config.await_args.args[1]
        assert stored["auth"] == SAVED["auth"]
        assert stored["credentials"]["access_token"] == "at-new"
        svc.configuration_service.delete_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unreadable_config_is_retried_not_treated_as_gone(self) -> None:
        svc = _service()
        svc.configuration_service.get_config = AsyncMock(side_effect=[ConnectionError("kv down"), dict(SAVED)])

        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        svc.configuration_service.set_config.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unreadable_graph_is_retried_not_treated_as_gone(self) -> None:
        svc = _service(saved=dict(SAVED), apps=[ConnectionError("graph down"), {"id": "c1"}, {"id": "c1"}])

        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()):
            await svc._persist_refreshed_credentials("c1", KEY, _token(), SAVED["credentials"])

        svc.configuration_service.set_config.assert_awaited_once()
        svc.configuration_service.delete_config.assert_not_awaited()


class TestRefreshWritesOnlyThroughTheGuard:
    @pytest.mark.asyncio
    async def test_refresh_calls_provider_with_persist_false(self) -> None:
        svc = _service(saved=dict(SAVED))
        svc._build_complete_oauth_config = AsyncMock(return_value={})
        provider = MagicMock()
        provider.refresh_access_token = AsyncMock(return_value=_token())
        provider.close = AsyncMock()

        with patch(f"{MODULE}.carry_oauth_url_settings"), patch(f"{MODULE}.pin_oauth_urls"), \
             patch(f"{MODULE}.get_oauth_config", return_value=MagicMock()), \
             patch("app.connectors.core.base.token_service.oauth_service.OAuthProvider", return_value=provider):
            lock = MagicMock()
            lock.ensure_held = AsyncMock()
            token = await svc._perform_token_refresh_locked("c1", "Jira", "rt-old", MagicMock(), lock)

        assert token.access_token == "at-new"
        provider.refresh_access_token.assert_awaited_once_with("rt-old", persist=False)
        svc.configuration_service.set_config.assert_awaited_once()


class TestCancelOnDelete:
    @pytest.mark.asyncio
    async def test_cancel_connector_refresh_cancels_task(self) -> None:
        svc = _service()
        task = asyncio.create_task(asyncio.sleep(3600))
        svc._refresh_tasks["c1"] = task
        svc._scheduled_at["c1"] = _token().created_at

        svc.cancel_connector_refresh("c1")
        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelled()
        assert "c1" not in svc._scheduled_at

    def test_cancel_without_a_task_is_harmless(self) -> None:
        svc = _service()
        svc.cancel_connector_refresh("c1")
        assert svc._refresh_tasks == {}


class TestDeletingConnectorsAreNotRefreshed:
    @pytest.mark.asyncio
    async def test_scan_skips_deleting_apps(self) -> None:
        svc = _service(saved=dict(SAVED))
        connectors = [
            {"_key": "c1", "authType": "OAUTH", "status": "DELETING"},
            {"_key": "c2", "authType": "OAUTH"},
        ]

        found = await svc._filter_authenticated_oauth_connectors(connectors)

        assert [c["_key"] for c in found] == ["c2"]

    @pytest.mark.asyncio
    async def test_schedule_refuses_deleting_connector(self) -> None:
        svc = _service(apps=[{"id": "c1", "status": "DELETING"}])
        svc._create_refresh_task = MagicMock()

        await svc.schedule_token_refresh("c1", "Jira", _token())

        svc._create_refresh_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_connector_gone_not_rescheduled(self) -> None:
        svc = _service()
        svc._load_token_from_config = AsyncMock(return_value=(OAuthToken(
            access_token="a", refresh_token="r", expires_in=100, created_at=datetime(2000, 1, 1)), True))  # noqa: DTZ001 - OAuthToken keeps naive local time
        svc._perform_token_refresh = AsyncMock(side_effect=ConnectorGoneError("gone"))
        svc._create_refresh_task = MagicMock()

        await svc._refresh_connector_token("c1", "Jira")

        svc._create_refresh_task.assert_not_called()
        assert "c1" not in svc._refresh_tasks
