"""Unit tests for app.connectors.core.base.token_service.mcp_token_refresh_service."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp.models import OAuthTokens
from app.connectors.core.base.token_service.mcp_token_refresh_service import (
    MAX_REFRESH_TOKEN_INVALID_FAILURES,
    PROACTIVE_REFRESH_WINDOW_SECONDS,
    MCPTokenRefreshService,
)
from app.utils import logging_fields
from app.utils.logger import log_record_fields
from app.utils.structured_logging import DefaultLoggingProvider
from tests.support.config_double import bridge_cas
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator


@pytest.fixture(autouse=True)
def _no_cluster_lock() -> "Iterator[None]":
    """The shared-store refresh lock has its own tests; here the config service is a bare mock."""
    from contextlib import asynccontextmanager

    class _Lock:
        async def held(self) -> bool:
            return True

    @asynccontextmanager
    async def _held(*_args: object, **_kwargs: object) -> "AsyncIterator[_Lock]":
        yield _Lock()

    with patch("app.agents.mcp.token_refresh._cluster_refresh_lock", _held):
        yield


@pytest.fixture(autouse=True)
def _the_credentials_instance_exists() -> "Iterator[None]":
    """A refresh runs with the target check on: the credential's instance exists and has not moved its target."""
    async def instance_record(instance_id: str, _owner_id: str, _org_id: object, _config_service: object) -> dict:
        return {"_id": instance_id, "isCustom": True, "transport": "streamable_http", "authMode": "oauth",
                "url": "https://mcp.example.com/mcp", "tokenUrl": "https://example.com/token"}

    with patch("app.agents.mcp.service.instance_record", instance_record):
        yield


CONFIG_PATH = "/services/mcp/credentials/inst-1/user-1"


@pytest.fixture
def mock_config_service() -> MagicMock:
    svc = MagicMock()
    svc.get_config = AsyncMock(return_value=None)
    svc.set_config = AsyncMock(return_value=True)
    bridge_cas(svc)
    svc.delete_config = AsyncMock(return_value=True)
    svc.list_keys_in_directory = AsyncMock(return_value=[])
    return svc


@pytest.fixture
def service(mock_config_service: MagicMock) -> MCPTokenRefreshService:
    return MCPTokenRefreshService(mock_config_service)


def _oauth_token_dict(expires_in: int = 3600, refresh_token: str = "refresh-1", token_url: str = "https://example.com/token") -> dict:
    return {
        "accessToken": "access-1",
        "tokenType": "Bearer",
        "refreshToken": refresh_token,
        "expiresIn": expires_in,
        "tokenUrl": token_url,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }


class TestLoadTokenFromConfig:
    @pytest.mark.asyncio
    async def test_not_authenticated_returns_false(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.get_config = AsyncMock(return_value={"isAuthenticated": False})
        token, has_oauth, _ = await service._load_token_from_config(CONFIG_PATH)
        assert has_oauth is False
        assert token is None

    @pytest.mark.asyncio
    async def test_no_refresh_token_returns_false(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": {"accessToken": "tok"}}
        )
        _, has_oauth, _ = await service._load_token_from_config(CONFIG_PATH)
        assert has_oauth is False

    @pytest.mark.asyncio
    async def test_valid_oauth_record_parsed(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict()}
        )
        token, has_oauth, _ = await service._load_token_from_config(CONFIG_PATH)
        assert has_oauth is True
        assert token.access_token == "access-1"
        assert token.refresh_token == "refresh-1"

    @pytest.mark.asyncio
    async def test_non_dict_record_returns_false(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.get_config = AsyncMock(return_value=None)
        _, has_oauth, _ = await service._load_token_from_config(CONFIG_PATH)
        assert has_oauth is False


class TestCalculateRefreshDelay:
    def test_no_expiry_refreshes_immediately(self, service: MCPTokenRefreshService) -> None:
        token = OAuthTokens(access_token="tok", expires_in=None)
        delay, _ = service._calculate_refresh_delay(token)
        assert delay == 0.0

    def test_long_lived_token_uses_proactive_window(self, service: MCPTokenRefreshService) -> None:
        created = datetime.now(timezone.utc)
        token = OAuthTokens(access_token="tok", expires_in=7200, created_at=created)
        delay, refresh_time = service._calculate_refresh_delay(token)
        expected_refresh_time = created + timedelta(seconds=7200 - PROACTIVE_REFRESH_WINDOW_SECONDS)
        assert abs((refresh_time - expected_refresh_time).total_seconds()) < 1

    def test_short_lived_token_uses_ratio_window(self, service: MCPTokenRefreshService) -> None:
        created = datetime.now(timezone.utc)
        token = OAuthTokens(access_token="tok", expires_in=120, created_at=created)
        delay, refresh_time = service._calculate_refresh_delay(token)
        # 20% of 120s = 24s, which is below the 60s floor, so the floor (min(60, 119)) applies.
        expected_refresh_time = created + timedelta(seconds=120 - 60)
        assert abs((refresh_time - expected_refresh_time).total_seconds()) < 1

    def test_already_expired_returns_zero_or_negative_delay(self, service: MCPTokenRefreshService) -> None:
        created = datetime.now(timezone.utc) - timedelta(hours=2)
        token = OAuthTokens(access_token="tok", expires_in=3600, created_at=created)
        delay, _ = service._calculate_refresh_delay(token)
        assert delay <= 0


class TestPerformTokenRefresh:
    @pytest.mark.asyncio
    async def test_refreshes_using_persisted_token_url_and_dcr_client(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock
    ) -> None:
        record = {"oauthTokens": _oauth_token_dict(token_url="https://custom.example.com/token")}

        async def _get_config_side_effect(path, default=None, use_cache=False):
            if path == CONFIG_PATH:
                return record
            if path.endswith("/dcr-client"):
                return {"clientId": "dcr-cid", "clientSecret": "dcr-secret"}
            return None

        mock_config_service.get_config = AsyncMock(side_effect=_get_config_side_effect)

        new_tokens = OAuthTokens(access_token="new-access", refresh_token="new-refresh", expires_in=3600, token_url="https://custom.example.com/token")
        with patch.object(oauth_client_module, "refresh_access_token", new=AsyncMock(return_value=new_tokens)) as mock_refresh:
            result = await service._perform_token_refresh(CONFIG_PATH, "refresh-1")

        assert result.access_token == "new-access"
        mock_refresh.assert_awaited_once()
        call_kwargs = mock_refresh.await_args.kwargs
        assert call_kwargs["token_url"] == "https://custom.example.com/token"
        assert call_kwargs["client_id"] == "dcr-cid"
        mock_config_service.set_config.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_token_url_raises(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        record = {"oauthTokens": {"accessToken": "tok", "refreshToken": "refresh-1"}}
        mock_config_service.get_config = AsyncMock(return_value=record)
        with pytest.raises(ValueError, match="tokenUrl"):
            await service._perform_token_refresh(CONFIG_PATH, "refresh-1")

    @pytest.mark.asyncio
    async def test_missing_client_config_raises(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        record = {"oauthTokens": _oauth_token_dict()}
        mock_config_service.get_config = AsyncMock(return_value=record)
        with pytest.raises(ValueError, match="OAuth client"):
            await service._perform_token_refresh(CONFIG_PATH, "refresh-1")

    @pytest.mark.asyncio
    async def test_falls_back_to_admin_oauth_client_when_no_dcr(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock
    ) -> None:
        record = {"oauthTokens": _oauth_token_dict()}

        async def _get_config_side_effect(path, default=None, use_cache=False):
            if path == CONFIG_PATH:
                return record
            if "dcr-client" in path:
                return None
            if "oauth-clients" in path:
                return {"clientId": "shared-cid", "clientSecret": "shared-secret"}
            return None

        mock_config_service.get_config = AsyncMock(side_effect=_get_config_side_effect)
        new_tokens = OAuthTokens(access_token="new-access", expires_in=3600)
        with patch.object(oauth_client_module, "refresh_access_token", new=AsyncMock(return_value=new_tokens)) as mock_refresh:
            await service._perform_token_refresh(CONFIG_PATH, "refresh-1")

        assert mock_refresh.await_args.kwargs["client_id"] == "shared-cid"


# The in-process count is left for a refused request shape (a grant or client refusal is token_refresh's shared rule).
REFUSED_REQUEST = oauth_client_module.MCPRefreshTokenInvalidError("refused", error_code="invalid_scope")


class TestHandleRefreshTokenInvalid:
    @pytest.mark.asyncio
    async def test_deactivates_only_on_threshold_rejection(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock
    ) -> None:
        error = REFUSED_REQUEST

        for _ in range(MAX_REFRESH_TOKEN_INVALID_FAILURES - 1):
            await service._handle_refresh_token_invalid(CONFIG_PATH, error)

        mock_config_service.set_config.assert_not_awaited()
        assert service._invalid_refresh_failures[CONFIG_PATH] == MAX_REFRESH_TOKEN_INVALID_FAILURES - 1

        mock_config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        await service._handle_refresh_token_invalid(CONFIG_PATH, error)

        mock_config_service.set_config.assert_awaited_once()
        path, record = mock_config_service.set_config.await_args.args
        assert path == CONFIG_PATH
        assert record["isAuthenticated"] is False
        assert record["deauthReason"] == "refresh_token_invalid"
        assert CONFIG_PATH not in service._invalid_refresh_failures

    @pytest.mark.asyncio
    async def test_tolerates_missing_record_on_deactivation(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock
    ) -> None:
        error = REFUSED_REQUEST
        mock_config_service.get_config = AsyncMock(return_value=None)

        for _ in range(MAX_REFRESH_TOKEN_INVALID_FAILURES):
            await service._handle_refresh_token_invalid(CONFIG_PATH, error)

        mock_config_service.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refusal_the_shared_rule_counts_is_not_counted_again(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock
    ) -> None:
        for error in (oauth_client_module.MCPRefreshTokenInvalidError("refresh_token is invalid"),
                      oauth_client_module.MCPOAuthError("refused", error_code="invalid_client", status=401)):
            for _ in range(MAX_REFRESH_TOKEN_INVALID_FAILURES):
                await service._handle_refresh_token_invalid(CONFIG_PATH, error)

        assert CONFIG_PATH not in service._invalid_refresh_failures
        mock_config_service.set_config.assert_not_awaited()


class TestScheduleTokenRefresh:
    @pytest.mark.asyncio
    async def test_no_expiry_skips_scheduling(self, service: MCPTokenRefreshService) -> None:
        token = OAuthTokens(access_token="tok", expires_in=None)
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH not in service._refresh_tasks

    @pytest.mark.asyncio
    async def test_schedules_a_task(self, service: MCPTokenRefreshService) -> None:
        token = OAuthTokens(access_token="tok", expires_in=3600)
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH in service._refresh_tasks
        service.cancel_refresh_task(CONFIG_PATH)

    @pytest.mark.asyncio
    async def test_does_not_reschedule_within_cooldown_when_refresh_needed_immediately(
        self, service: MCPTokenRefreshService,
    ) -> None:
        """Cooldown only guards the delay<=0 branch (repeated immediate-refresh attempts
        on an already-/near-expired token) — see
        test_reschedules_immediately_after_refresh_despite_cooldown for the branch it must
        NOT gate."""
        import time

        service._last_refresh_time[CONFIG_PATH] = time.time()
        token = OAuthTokens(
            access_token="tok", expires_in=3600,
            created_at=datetime.now(timezone.utc) - timedelta(hours=2),  # already expired -> delay <= 0
        )
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH not in service._refresh_tasks

    @pytest.mark.asyncio
    async def test_reschedules_immediately_after_refresh_despite_cooldown(
        self, service: MCPTokenRefreshService,
    ) -> None:
        """`_refresh_credential` sets `_last_refresh_time` to "now" and then immediately
        calls `schedule_token_refresh` with the newly-refreshed token to schedule the NEXT
        refresh — that call must not be swallowed by the cooldown just because it's racing
        the timestamp it itself just set, or recovery falls back to the slow 5-minute
        periodic sweep."""
        import time

        service._last_refresh_time[CONFIG_PATH] = time.time()
        token = OAuthTokens(access_token="tok", expires_in=3600)  # freshly issued, real future expiry
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH in service._refresh_tasks
        service.cancel_refresh_task(CONFIG_PATH)


class TestCancelRefreshTasks:
    @pytest.mark.asyncio
    async def test_cancel_refresh_task_removes_entry(self, service: MCPTokenRefreshService) -> None:
        token = OAuthTokens(access_token="tok", expires_in=3600)
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH in service._refresh_tasks
        service.cancel_refresh_task(CONFIG_PATH)
        assert CONFIG_PATH not in service._refresh_tasks

    def test_cancel_refresh_task_missing_is_noop(self, service: MCPTokenRefreshService) -> None:
        service.cancel_refresh_task("/does/not/exist")  # should not raise

    @pytest.mark.asyncio
    async def test_cancel_refresh_tasks_for_instance(self, service: MCPTokenRefreshService) -> None:
        token = OAuthTokens(access_token="tok", expires_in=3600)
        await service.schedule_token_refresh("/services/mcp/credentials/inst-1/user-1", token)
        await service.schedule_token_refresh("/services/mcp/credentials/inst-1/user-2", token)
        await service.schedule_token_refresh("/services/mcp/credentials/inst-2/user-1", token)

        cancelled_count = service.cancel_refresh_tasks_for_instance("inst-1")

        assert cancelled_count == 2
        assert "/services/mcp/credentials/inst-2/user-1" in service._refresh_tasks
        service.cancel_refresh_task("/services/mcp/credentials/inst-2/user-1")


class TestStartStop:
    @pytest.mark.asyncio
    async def test_start_and_stop(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(return_value=[])
        await service.start(wait_for_initial_refresh=True)
        assert service._running is True
        await service.stop()
        assert service._running is False

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self, service: MCPTokenRefreshService, mock_config_service: MagicMock) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(return_value=[])
        await service.start(wait_for_initial_refresh=True)
        await service.start(wait_for_initial_refresh=True)
        await service.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_background_loop_tasks(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        """The periodic-check/state-sweep loops (and a backgrounded initial scan) must be
        cancelled directly by stop() — merely flipping `_running` would leave them running
        until their current `asyncio.sleep()` elapses, able to schedule new refreshes after
        shutdown."""
        mock_config_service.list_keys_in_directory = AsyncMock(return_value=[])
        await service.start(wait_for_initial_refresh=False)
        tasks = list(service._background_tasks)
        assert len(tasks) == 3  # initial scan + periodic refresh check + periodic state sweep

        await service.stop()

        assert service._background_tasks == []
        await asyncio.sleep(0)  # let cancellation propagate
        assert all(task.cancelled() or task.done() for task in tasks)


class TestRefreshAllTokensInternal:
    @pytest.mark.asyncio
    async def test_list_keys_failure_is_swallowed(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("etcd down"))
        await service._refresh_all_tokens_internal()  # no raise

    @pytest.mark.asyncio
    async def test_skips_nested_credential_subkeys_and_refreshes_leaf(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(
            return_value=[
                "/services/mcp/credentials/inst-1/user-1/dcr-client",  # nested — skip
                CONFIG_PATH,
            ]
        )
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict()}
        )

        with patch.object(service, "_refresh_credential", new=AsyncMock()) as refresh:
            await service._refresh_all_tokens_internal()

        refresh.assert_awaited_once_with(CONFIG_PATH)

    @pytest.mark.asyncio
    async def test_already_scheduled_credentials_are_not_re_read(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(
            return_value=[CONFIG_PATH, "/services/mcp/credentials/inst-2/user-1"]
        )
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict()}
        )
        scheduled = asyncio.get_running_loop().create_future()
        service._refresh_tasks[CONFIG_PATH] = scheduled

        with patch.object(service, "_refresh_credential", new=AsyncMock()) as refresh:
            await service._refresh_all_tokens_internal()

        refresh.assert_awaited_once_with("/services/mcp/credentials/inst-2/user-1")
        read_paths = [c.args[0] for c in mock_config_service.get_config.await_args_list]
        assert CONFIG_PATH not in read_paths
        scheduled.cancel()

    @pytest.mark.asyncio
    async def test_per_credential_errors_do_not_abort_scan(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.list_keys_in_directory = AsyncMock(
            return_value=[CONFIG_PATH, "/services/mcp/credentials/inst-2/user-1"]
        )
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict()}
        )

        async def _boom(path: str) -> None:
            if path == CONFIG_PATH:
                raise RuntimeError("refresh failed")

        with patch.object(service, "_refresh_credential", new=AsyncMock(side_effect=_boom)) as refresh:
            await service._refresh_all_tokens_internal()

        assert refresh.await_count == 2


class TestLoadTokenParseFailure:
    """A saved record the background refresh can't parse is never refreshed ahead of expiry, so it is said once an
    hour as misconfigured, with the org, never at DEBUG only (F26e: main skipped it silently)."""

    @pytest.fixture(autouse=True)
    def _fresh_gate(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setattr("app.utils.logger.get_provider", lambda: DefaultLoggingProvider())
        monkeypatch.setattr(logging_fields, "_log_once_last", {})
        caplog.set_level(logging.DEBUG)

    @staticmethod
    def _checks(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
        return [{"level": r.levelno, **log_record_fields(r)} for r in caplog.records
                if r.getMessage() == "credential_refresh.check_failed"]

    @pytest.mark.asyncio
    async def test_invalid_oauth_token_shape_returns_false_and_says_so(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_config_service.get_config = AsyncMock(
            return_value={
                "isAuthenticated": True,
                "orgId": "org-1",
                "oauthTokens": {"refreshToken": "rt"},  # missing required accessToken
            }
        )
        token, has_oauth, org_id = await service._load_token_from_config(CONFIG_PATH)

        assert (token, has_oauth, org_id) == (None, False, "org-1")
        [check] = self._checks(caplog)
        assert check.items() >= {
            "level": logging.ERROR, "outcome": "failure", "error_class": "misconfigured", "reason": "malformed_token",
            "error_type": "MCPMalformedTokenError", "mcp_server_id": "inst-1", "owner_id": "user-1", "org_id": "org-1",
        }.items()
        assert "access_token" in str(check["error_message"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("oauth", [
        {"expiresIn": "soon-FIELD-MARKER-26E"}, {"expiresIn": 10**20}, {"createdAt": "bad-FIELD-MARKER-26E"},
    ], ids=["expires_in_text", "expires_in_past_the_bound", "created_at_text"])
    async def test_a_scan_says_it_once_an_hour_with_the_org_and_goes_on(
        self, caplog: pytest.LogCaptureFixture, oauth: dict[str, object],
    ) -> None:
        bad, good = CONFIG_PATH, "/services/mcp/credentials/inst-2/user-1"
        tokens = {"accessToken": "at", "refreshToken": "rt", "tokenUrl": "https://auth.example.com/token"}
        store = FakeConfigService({
            "/services/mcp/instances/inst-1": {"_id": "inst-1"}, "/services/mcp/instances/inst-2": {"_id": "inst-2"},
            bad: {"isAuthenticated": True, "orgId": "org-1", "oauthTokens": {**tokens, "expiresIn": 3600, **oauth}},
            good: {"isAuthenticated": True, "orgId": "org-1", "oauthTokens": tokens},
        })
        service = MCPTokenRefreshService(store)

        with patch.object(service, "_refresh_credential", new=AsyncMock()) as refresh:
            await service._refresh_all_tokens_internal()
            await service._refresh_all_tokens_internal()

        assert [(c["level"], c["error_class"], c["reason"], c["trigger"], c["org_id"]) for c in self._checks(caplog)] == [
            (logging.ERROR, "misconfigured", "malformed_token", "scan", "org-1"),
            (logging.DEBUG, "misconfigured", "malformed_token", "scan", "org-1"),
        ]
        assert [call.args[0] for call in refresh.await_args_list] == [good, good]  # the scan goes on to the next
        assert "FIELD-MARKER-26E" not in caplog.text


class TestRefreshCredential:
    @pytest.mark.asyncio
    async def test_immediate_refresh_then_reschedule(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        expired = _oauth_token_dict(expires_in=3600)
        expired["createdAt"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": expired}
        )
        new_token = OAuthTokens(access_token="new", refresh_token="nr", expires_in=3600)

        with (
            patch.object(service, "_perform_token_refresh", new=AsyncMock(return_value=new_token)) as perform,
            patch.object(service, "schedule_token_refresh", new=AsyncMock()) as schedule,
        ):
            await service._refresh_credential(CONFIG_PATH)

        perform.assert_awaited_once()
        # Another replica may already have rotated this token; the shared refresh checks.
        assert perform.await_args.kwargs["stale_access_token"] == "access-1"
        schedule.assert_awaited_once_with(CONFIG_PATH, new_token)

    @pytest.mark.asyncio
    async def test_future_expiry_schedules_without_refreshing(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict(expires_in=7200)}
        )

        with (
            patch.object(service, "_perform_token_refresh", new=AsyncMock()) as perform,
            patch.object(service, "schedule_token_refresh", new=AsyncMock()) as schedule,
        ):
            await service._refresh_credential(CONFIG_PATH)

        perform.assert_not_awaited()
        schedule.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_token_without_an_expiry_is_left_alone(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": _oauth_token_dict(expires_in=0)}
        )

        with (
            patch.object(service, "_perform_token_refresh", new=AsyncMock()) as perform,
            patch.object(service, "schedule_token_refresh", new=AsyncMock()) as schedule,
        ):
            await service._refresh_credential(CONFIG_PATH)

        # Refreshing on every pass would spend refresh tokens; a 401 refreshes it when needed.
        perform.assert_not_awaited()
        schedule.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invalid_refresh_token_is_handled(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        expired = _oauth_token_dict(expires_in=3600)
        expired["createdAt"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        mock_config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "oauthTokens": expired}
        )

        with (
            patch.object(
                service,
                "_perform_token_refresh",
                new=AsyncMock(side_effect=oauth_client_module.MCPRefreshTokenInvalidError("invalid_grant")),
            ),
            patch.object(service, "_handle_refresh_token_invalid", new=AsyncMock()) as handle,
        ):
            await service._refresh_credential(CONFIG_PATH)

        handle.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_credential_no_longer_oauth(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        mock_config_service.get_config = AsyncMock(return_value={"isAuthenticated": False})
        with patch.object(service, "_perform_token_refresh", new=AsyncMock()) as perform:
            await service._refresh_credential(CONFIG_PATH)
        perform.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lock_timeout_aborts(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        lock = asyncio.Lock()
        await lock.acquire()
        service._credential_locks[CONFIG_PATH] = lock

        with patch(
            "app.connectors.core.base.token_service.mcp_token_refresh_service.LOCK_TIMEOUT_SECONDS",
            0.01,
        ):
            await service._refresh_credential(CONFIG_PATH)

        lock.release()
        mock_config_service.get_config.assert_not_awaited()


class TestHandleRefreshTokenInvalidPersistenceError:
    @pytest.mark.asyncio
    async def test_set_config_failure_is_logged_not_raised(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        error = REFUSED_REQUEST
        mock_config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        mock_config_service.set_config = AsyncMock(side_effect=RuntimeError("write failed"))
        bridge_cas(mock_config_service)

        for _ in range(MAX_REFRESH_TOKEN_INVALID_FAILURES):
            await service._handle_refresh_token_invalid(CONFIG_PATH, error)

        mock_config_service.set_config.assert_awaited()


class TestDelayedRefreshAndPeriodicLoops:
    @pytest.mark.asyncio
    async def test_delayed_refresh_runs_and_clears_task_slot(
        self, service: MCPTokenRefreshService,
    ) -> None:
        with patch.object(service, "_refresh_credential", new=AsyncMock()) as refresh:
            task = asyncio.create_task(service._delayed_refresh(CONFIG_PATH, 0.01))
            service._refresh_tasks[CONFIG_PATH] = task
            await task

        refresh.assert_awaited_once_with(CONFIG_PATH)
        assert CONFIG_PATH not in service._refresh_tasks

    @pytest.mark.asyncio
    async def test_delayed_refresh_swallows_non_cancel_errors(
        self, service: MCPTokenRefreshService,
    ) -> None:
        with patch.object(
            service, "_refresh_credential", new=AsyncMock(side_effect=RuntimeError("boom"))
        ):
            task = asyncio.create_task(service._delayed_refresh(CONFIG_PATH, 0))
            service._refresh_tasks[CONFIG_PATH] = task
            await task  # no raise
        assert CONFIG_PATH not in service._refresh_tasks

    @pytest.mark.asyncio
    async def test_periodic_refresh_check_exits_on_cancel(
        self, service: MCPTokenRefreshService,
    ) -> None:
        service._running = True

        async def _sleep(_seconds: float) -> None:
            raise asyncio.CancelledError

        with (
            patch(
                "app.connectors.core.base.token_service.mcp_token_refresh_service.asyncio.sleep",
                new=_sleep,
            ),
            patch.object(service, "_refresh_all_tokens", new=AsyncMock()) as refresh_all,
        ):
            await service._periodic_refresh_check()

        refresh_all.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_periodic_state_sweep_deletes_expired(
        self, service: MCPTokenRefreshService, mock_config_service: MagicMock,
    ) -> None:
        service._running = True
        mock_config_service.list_keys_in_directory = AsyncMock(return_value=["/services/mcp/oauth-states/a"])
        mock_config_service.get_config = AsyncMock(return_value={"expiresAt": 1})
        mock_config_service.delete_config = AsyncMock()

        sleep_calls = 0

        async def _sleep(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1:
                return
            service._running = False

        with patch(
            "app.connectors.core.base.token_service.mcp_token_refresh_service.asyncio.sleep",
            new=_sleep,
        ):
            await service._periodic_state_sweep()

        mock_config_service.delete_config.assert_awaited_once_with("/services/mcp/oauth-states/a")

    @pytest.mark.asyncio
    async def test_schedule_replaces_completed_task(
        self, service: MCPTokenRefreshService,
    ) -> None:
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        service._refresh_tasks[CONFIG_PATH] = done
        token = OAuthTokens(access_token="tok", expires_in=3600)
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert CONFIG_PATH in service._refresh_tasks
        assert service._refresh_tasks[CONFIG_PATH] is not done
        service.cancel_refresh_task(CONFIG_PATH)

    @pytest.mark.asyncio
    async def test_schedule_skips_when_live_task_already_pending(
        self, service: MCPTokenRefreshService,
    ) -> None:
        pending = asyncio.create_task(asyncio.sleep(60))
        service._refresh_tasks[CONFIG_PATH] = pending
        token = OAuthTokens(access_token="tok", expires_in=3600)
        await service.schedule_token_refresh(CONFIG_PATH, token)
        assert service._refresh_tasks[CONFIG_PATH] is pending
        pending.cancel()
        try:
            await pending
        except asyncio.CancelledError:
            pass
        service._refresh_tasks.pop(CONFIG_PATH, None)
