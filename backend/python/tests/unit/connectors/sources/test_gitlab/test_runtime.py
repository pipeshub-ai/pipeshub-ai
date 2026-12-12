"""Unit tests for gitlab RuntimeHelper.

Covers:
- _is_auth_error / _is_auth_error_exc: auth error detection
- ds_call / ds_call_async: timeout, success, auth-retry wiring
- call_with_auth_retry: first attempt success, auth failure → retry, non-auth no retry
- refresh_token_if_needed: token sync, API_TOKEN skip, no client no-op
- force_refresh_oauth_token: API_TOKEN skip, missing refresh_token, success path
- paged_list: single page, partial failure
- shutdown: executor shutdown
"""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from gitlab.exceptions import GitlabAuthenticationError

from app.connectors.sources.gitlab.runtime import (
    CallPolicy,
    CallsStopped,
    RuntimeHelper,
    call_policy,
)
from app.sources.client.gitlab.gitlab import GitLabResponse
from tests.support.eventually import until

from .conftest import make_mock_connector

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.anyio


def _make_runtime() -> tuple[MagicMock, RuntimeHelper]:
    c = make_mock_connector()
    # RuntimeHelper.__init__ creates an executor and binds it to c._gitlab_executor
    c._gitlab_executor = None  # will be overwritten by RuntimeHelper.__init__
    runtime = RuntimeHelper(c)
    return c, runtime


# ===========================================================================
# Auth error detection
# ===========================================================================


class TestIsAuthError:
    def test_none_response_is_not_auth_error(self) -> None:
        assert RuntimeHelper._is_auth_error(None) is False

    def test_successful_response_is_not_auth_error(self) -> None:
        res = MagicMock()
        res.success = True
        assert RuntimeHelper._is_auth_error(res) is False

    def test_failed_response_with_auth_marker_is_auth_error(self) -> None:
        res = MagicMock()
        res.success = False
        res.status_code = None  # no status known: the error text decides
        res.error = "401 unauthorized"
        assert RuntimeHelper._is_auth_error(res) is True

    def test_failed_response_with_authentication_marker(self) -> None:
        res = MagicMock()
        res.success = False
        res.status_code = None  # no status known: the error text decides
        res.error = "authentication failure"
        assert RuntimeHelper._is_auth_error(res) is True

    def test_failed_response_with_unrelated_error_is_not_auth(self) -> None:
        res = MagicMock()
        res.success = False
        res.error = "500 internal server error"
        assert RuntimeHelper._is_auth_error(res) is False

    def test_empty_error_string(self) -> None:
        res = MagicMock()
        res.success = False
        res.error = ""
        assert RuntimeHelper._is_auth_error(res) is False


class TestIsAuthErrorExc:
    def test_gitlab_auth_exception_is_true(self) -> None:
        exc = GitlabAuthenticationError("401")
        assert RuntimeHelper._is_auth_error_exc(exc) is True

    def test_value_error_is_not_auth_error(self) -> None:
        assert RuntimeHelper._is_auth_error_exc(ValueError("bad")) is False

    def test_runtime_error_is_not_auth_error(self) -> None:
        assert RuntimeHelper._is_auth_error_exc(RuntimeError("fail")) is False


# ===========================================================================
# call_with_auth_retry
# ===========================================================================


class TestCallWithAuthRetry:
    async def test_first_attempt_success_no_retry(self) -> None:
        c, runtime = _make_runtime()
        success_res = GitLabResponse(success=True, data={"id": 1})

        called = []

        async def op() -> GitLabResponse:
            called.append(1)
            return success_res

        result = await runtime.call_with_auth_retry(op)
        assert result.success is True
        assert len(called) == 1

    async def test_auth_error_triggers_refresh_and_retry(self) -> None:
        c, runtime = _make_runtime()
        auth_fail = GitLabResponse(success=False, data=None, error="401 unauthorized")
        success_res = GitLabResponse(success=True, data={"id": 1})

        responses = [auth_fail, success_res]
        call_count = [0]

        async def op() -> GitLabResponse:
            call_count[0] += 1
            return responses.pop(0)

        runtime.force_refresh_oauth_token = AsyncMock(return_value=True)
        result = await runtime.call_with_auth_retry(op)
        assert call_count[0] == 2
        assert result.success is True

    async def test_auth_error_refresh_fails_returns_original_error(self) -> None:
        c, runtime = _make_runtime()
        auth_fail = GitLabResponse(success=False, data=None, error="401 unauthorized")

        runtime.force_refresh_oauth_token = AsyncMock(return_value=False)

        async def op() -> GitLabResponse:
            return auth_fail

        result = await runtime.call_with_auth_retry(op)
        assert result.success is False

    async def test_non_auth_error_not_retried(self) -> None:
        c, runtime = _make_runtime()
        server_err = GitLabResponse(success=False, data=None, error="500 internal error")
        call_count = [0]

        async def op() -> GitLabResponse:
            call_count[0] += 1
            return server_err

        result = await runtime.call_with_auth_retry(op)
        assert call_count[0] == 1
        assert result.success is False

    async def test_timeout_returns_failure_response(self) -> None:
        c, runtime = _make_runtime()

        async def slow_op() -> GitLabResponse:
            await asyncio.sleep(10)
            return GitLabResponse(success=True, data=None)

        result = await runtime.call_with_auth_retry(slow_op, timeout=0.01)
        assert result.success is False
        assert "timed out" in (result.error or "").lower()


# ===========================================================================
# refresh_token_if_needed
# ===========================================================================


class TestWorkerKeepsTheContext:
    async def test_a_data_source_call_runs_in_a_copy_of_the_callers_context(self) -> None:
        """AGENTS.md "Bind ids once": ``run_in_executor`` does not copy the context, so a line logged in the
        worker would lose the stream's bound ids."""
        import contextvars

        marker: contextvars.ContextVar[str] = contextvars.ContextVar("test_marker", default="unset")
        _, runtime = _make_runtime()
        seen: list[str] = []

        def op() -> GitLabResponse:
            seen.append(marker.get())
            marker.set("changed in the worker")
            return GitLabResponse(success=True, data=1)

        marker.set("bound by the caller")
        assert (await runtime.ds_call(op)).success
        assert seen == ["bound by the caller"]
        assert marker.get() == "bound by the caller"           # a copy: the worker's change stays there
        runtime.shutdown()

    async def test_a_paged_read_drains_its_pages_in_a_copy_of_the_callers_context(self) -> None:
        """Each further page is read while ``paged_list`` drains the iterator in the worker; a line logged
        there needs the caller's bound ids too."""
        import contextvars

        marker: contextvars.ContextVar[str] = contextvars.ContextVar("test_page_marker", default="unset")
        _, runtime = _make_runtime()

        def pages() -> Iterator[str]:
            for _ in range(3):
                seen = marker.get()
                marker.set("changed in the worker")
                yield seen

        def op(iterator: bool = False) -> GitLabResponse:
            return GitLabResponse(success=True, data=pages())

        marker.set("bound by the caller")
        res = await runtime.paged_list(op, progress_label="test context", progress_every=1)
        assert res.success and res.data == ["bound by the caller"] * 3     # a fresh copy for every batch
        assert marker.get() == "bound by the caller"
        runtime.shutdown()


class TestRefreshTokenIfNeeded:
    async def test_no_client_returns_early(self) -> None:
        c, runtime = _make_runtime()
        c.external_client = None

        await runtime.refresh_token_if_needed()
        c.config_service.get_config.assert_not_called()

    async def test_api_token_auth_skips_refresh(self) -> None:
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "API_TOKEN"}, "credentials": {}}
        )
        c.external_client = MagicMock()

        apply_called = []
        runtime._apply_access_token_to_clients = MagicMock(
            side_effect=lambda t: apply_called.append(t)
        )

        await runtime.refresh_token_if_needed()
        assert apply_called == []

    async def test_oauth_same_token_no_apply(self) -> None:
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "same-token"},
            }
        )
        mock_internal = MagicMock()
        mock_internal.get_token = MagicMock(return_value="same-token")
        c.external_client = MagicMock()
        c.external_client.get_client = MagicMock(return_value=mock_internal)

        apply_called = []
        runtime._apply_access_token_to_clients = MagicMock(
            side_effect=lambda t: apply_called.append(t)
        )

        await runtime.refresh_token_if_needed()
        assert apply_called == []

    async def test_oauth_new_token_applies(self) -> None:
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "fresh-token"},
            }
        )
        mock_internal = MagicMock()
        mock_internal.get_token = MagicMock(return_value="old-token")
        c.external_client = MagicMock()
        c.external_client.get_client = MagicMock(return_value=mock_internal)

        applied = []
        runtime._apply_access_token_to_clients = MagicMock(side_effect=lambda t: applied.append(t))

        await runtime.refresh_token_if_needed()
        assert applied == ["fresh-token"]


# ===========================================================================
# _apply_access_token_to_clients
# ===========================================================================


class TestApplyAccessToken:
    def test_empty_token_is_noop(self) -> None:
        c, runtime = _make_runtime()
        c.external_client = MagicMock()
        runtime._apply_access_token_to_clients("")
        c.external_client.get_client.assert_not_called()

    def test_token_set_on_internal_client_and_data_source(self) -> None:
        c, runtime = _make_runtime()
        internal_client = MagicMock()
        internal_client.get_token = MagicMock(return_value="old-token")
        c.external_client = MagicMock()
        c.external_client.get_client = MagicMock(return_value=internal_client)
        c.data_source = MagicMock()
        c.data_source.token = "old-token"

        runtime._apply_access_token_to_clients("new-token")
        internal_client.set_token.assert_called_once_with("new-token")
        assert c.data_source.token == "new-token"


# ===========================================================================
# shutdown
# ===========================================================================


class TestRuntimeShutdown:
    def test_shutdown_calls_executor_shutdown(self) -> None:
        c, runtime = _make_runtime()

        executor_mock = MagicMock()
        runtime._executor = executor_mock

        runtime.shutdown(wait=False)
        executor_mock.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_shutdown_with_wait_true(self) -> None:
        c, runtime = _make_runtime()

        executor_mock = MagicMock()
        runtime._executor = executor_mock

        runtime.shutdown(wait=True)
        executor_mock.shutdown.assert_called_once_with(wait=True, cancel_futures=False)


# ===========================================================================
# _apply_access_token_to_clients — no-op when same token
# ===========================================================================


class TestApplyAccessTokenNoop:
    def test_same_token_no_set_token_called(self) -> None:
        """When client already has the same token, set_token is NOT called."""
        c, runtime = _make_runtime()
        internal_client = MagicMock()
        internal_client.get_token = MagicMock(return_value="same-token")
        c.external_client = MagicMock()
        c.external_client.get_client = MagicMock(return_value=internal_client)
        c.data_source = MagicMock()
        c.data_source.token = "same-token"

        runtime._apply_access_token_to_clients("same-token")
        internal_client.set_token.assert_not_called()


# ===========================================================================
# refresh_token_if_needed — additional paths
# ===========================================================================


class TestRefreshTokenIfNeededAdditional:
    async def test_no_config_returns_early(self) -> None:
        """When config_service returns None, method returns early."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(return_value=None)
        c.external_client = MagicMock()
        applied = []
        runtime._apply_access_token_to_clients = MagicMock(side_effect=lambda t: applied.append(t))

        await runtime.refresh_token_if_needed()
        assert applied == []

    async def test_no_fresh_token_returns_early(self) -> None:
        """When credentials.access_token is empty, method returns early."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "OAUTH"}, "credentials": {"access_token": ""}}
        )
        c.external_client = MagicMock()
        applied = []
        runtime._apply_access_token_to_clients = MagicMock(side_effect=lambda t: applied.append(t))

        await runtime.refresh_token_if_needed()
        assert applied == []

    async def test_exception_logged_and_swallowed(self) -> None:
        """Exception during config read is logged, not propagated."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(side_effect=Exception("config error"))
        c.external_client = MagicMock()

        # Should not raise
        await runtime.refresh_token_if_needed()
        c.logger.warning.assert_called()


# ===========================================================================
# force_refresh_oauth_token — happy path and failure
# ===========================================================================


class TestForceRefreshOAuthToken:
    _PATCH_PATH = "app.connectors.core.base.token_service.startup_service.startup_service"

    async def test_api_token_auth_skips(self) -> None:
        """force_refresh_oauth_token returns False for API_TOKEN auth."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "API_TOKEN"}, "credentials": {}}
        )

        with patch(self._PATCH_PATH) as mock_ss:
            mock_refresh = MagicMock()
            mock_ss.get_token_refresh_service = MagicMock(return_value=mock_refresh)
            result = await runtime.force_refresh_oauth_token()
        assert result is False

    async def test_no_refresh_token_returns_false(self) -> None:
        """force_refresh_oauth_token returns False when refresh_token is missing."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "OAUTH"}, "credentials": {}}
        )

        with patch(self._PATCH_PATH) as mock_ss:
            mock_refresh = MagicMock()
            mock_ss.get_token_refresh_service = MagicMock(return_value=mock_refresh)
            result = await runtime.force_refresh_oauth_token()
        assert result is False

    async def test_successful_refresh_returns_true(self) -> None:
        """force_refresh_oauth_token returns True when refresh succeeds."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"refresh_token": "tok-refresh"},
            }
        )
        runtime.refresh_token_if_needed = AsyncMock()

        mock_refresh = MagicMock()
        mock_refresh.refresh_now = AsyncMock()

        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=mock_refresh)
            result = await runtime.force_refresh_oauth_token()
        assert result is True
        mock_refresh.refresh_now.assert_called_once()

    async def test_concurrent_401s_refresh_only_once(self) -> None:
        """GitLab refresh tokens are single-use: N concurrent 401s must produce
        ONE refresh_now call, with the waiters reusing the rotated token instead
        of each performing a real refresh.

        Nothing on the apply path is mocked. That matters: the winner pushes the
        rotated token into the client, so a guard that compares etcd against the
        client sees them equal and refreshes again. Stubbing
        ``refresh_token_if_needed`` / ``_apply_access_token_to_clients`` pins the
        client token and hides exactly that.
        """
        import asyncio

        creds = {"access_token": "old-access", "refresh_token": "tok-refresh"}
        client_token = {"value": "old-access"}

        c, runtime = _make_runtime()
        internal_client = MagicMock()
        internal_client.get_token.side_effect = lambda: client_token["value"]
        internal_client.set_token.side_effect = (
            lambda t: client_token.__setitem__("value", t)
        )
        c.external_client = MagicMock()
        c.external_client.get_client.return_value = internal_client
        c.data_source = MagicMock()

        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "OAUTH"}, "credentials": creds}
        )

        async def _rotate(*_args, **_kwargs):
            # Suspend like the real HTTP refresh does. Without a genuine yield
            # here a bare AsyncMock never reaches the event loop, so task 1 runs
            # to completion before task 2 starts and the 401s are serial rather
            # than concurrent — the test would pass no matter what the guard did.
            await asyncio.sleep(0)
            # The real service stores a new pair; later config reads see it.
            creds["access_token"] = "new-access"
            creds["refresh_token"] = "tok-refresh-2"

        mock_refresh = MagicMock()
        mock_refresh.refresh_now = AsyncMock(side_effect=_rotate)

        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=mock_refresh)
            results = await asyncio.gather(
                *(runtime.force_refresh_oauth_token() for _ in range(5))
            )

        assert all(results)
        mock_refresh.refresh_now.assert_awaited_once()
        # The winner really did push the rotated token through to the client.
        assert client_token["value"] == "new-access"
        assert c.data_source.token == "new-access"

    async def test_already_rotated_token_is_applied_without_refresh(self) -> None:
        """When the stored access token already differs from the client's, a
        concurrent refresh (or the background refresher) beat us to it — apply
        it and never touch the single-use refresh token."""
        c, runtime = _make_runtime()
        c.external_client = MagicMock()
        c.external_client.get_client.return_value.get_token.return_value = "old-access"
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "new-access", "refresh_token": "tok-refresh"},
            }
        )
        runtime._apply_access_token_to_clients = MagicMock()

        mock_refresh = MagicMock()
        mock_refresh.refresh_now = AsyncMock()
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=mock_refresh)
            result = await runtime.force_refresh_oauth_token()

        assert result is True
        runtime._apply_access_token_to_clients.assert_called_once_with("new-access")
        mock_refresh.refresh_now.assert_not_awaited()

    async def test_exception_returns_false(self) -> None:
        """Exception during refresh is caught and returns False."""
        c, runtime = _make_runtime()
        c.config_service = AsyncMock()
        c.config_service.get_config = AsyncMock(side_effect=Exception("config fail"))

        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock())
            result = await runtime.force_refresh_oauth_token()
        assert result is False


# ===========================================================================
# _execute_gitlab_op — sync path
# ===========================================================================


class TestExecuteGitlabOpSyncPath:
    async def test_sync_callable_runs_on_executor(self) -> None:
        """A regular (non-coroutine) callable is dispatched to the executor."""
        c, runtime = _make_runtime()
        success_res = GitLabResponse(success=True, data="sync-result")

        def sync_op() -> GitLabResponse:
            return success_res

        result = await runtime._execute_gitlab_op(sync_op)
        assert result.success is True
        assert result.data == "sync-result"


# ===========================================================================
# paged_list — two-page drain and mid-iteration error
# ===========================================================================


class TestPagedList:
    async def test_two_page_drain(self) -> None:
        """paged_list accumulates items from iterator that spans two drain calls."""
        c, runtime = _make_runtime()

        # Create an iterator with 2 items
        items = [MagicMock(), MagicMock()]
        iter_data = iter(items)
        iter_res = GitLabResponse(success=True, data=iter_data)
        runtime.ds_call = AsyncMock(return_value=iter_res)

        result = await runtime.paged_list(
            MagicMock(),
            progress_label="test paged list",
            progress_every=1,
        )
        assert result.success is True
        assert len(result.data) == 2

    async def test_api_failure_returns_failure(self) -> None:
        """When ds_call fails, paged_list returns the failure immediately."""
        c, runtime = _make_runtime()
        runtime.ds_call = AsyncMock(return_value=GitLabResponse(success=False, data=None, error="forbidden"))

        result = await runtime.paged_list(
            MagicMock(),
            progress_label="test",
        )
        assert result.success is False


# ===========================================================================
# ds_call / ds_call_async — argument forwarding
# ===========================================================================


class TestDsCallArgForwarding:
    async def test_ds_call_forwards_args_and_kwargs(self) -> None:
        """ds_call passes positional and keyword args to the method."""
        c, runtime = _make_runtime()
        success_res = GitLabResponse(success=True, data="result")

        method = MagicMock(return_value=success_res)
        result = await runtime.ds_call(method, "arg1", key="value")

        method.assert_called_once_with("arg1", key="value")
        assert result.success is True

    async def test_ds_call_async_forwards_args(self) -> None:
        """ds_call_async passes positional and keyword args to the async method."""
        c, runtime = _make_runtime()
        success_res = GitLabResponse(success=True, data="async-result")

        async def async_method(*args, **kwargs) -> GitLabResponse:
            return success_res

        result = await runtime.ds_call_async(async_method, "arg1", key="value")
        assert result.success is True


# ===========================================================================
# What a 401 or a 429 means for the run
# ===========================================================================


class TestRunOutcome:
    _PATCH_PATH = "app.connectors.core.base.token_service.startup_service.startup_service"

    async def test_a_refreshed_token_that_could_not_be_installed_is_not_retried_or_refused(self) -> None:
        c, runtime = _make_runtime()
        c.external_client = MagicMock()
        c.external_client.get_client.return_value.get_token.return_value = "old"
        c.data_source = MagicMock(get_user=MagicMock(return_value=GitLabResponse(success=False, error="401", status_code=401)))
        # The config read after the refresh fails: the client keeps the old token.
        c.config_service.get_config = AsyncMock(side_effect=[
            {"auth": {"authType": "OAUTH"}, "credentials": {"access_token": "old", "refresh_token": "r"}},
            ConnectionError("store down"),
        ])
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        op = MagicMock(return_value=refused)
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock(refresh_now=AsyncMock()))
            response = await runtime.call_with_auth_retry(op)
        assert response is refused
        assert op.call_count == 1
        assert c.run_state.rejected is None

    async def test_a_rate_limited_answer_marks_the_run(self) -> None:
        c, runtime = _make_runtime()
        limited = GitLabResponse(success=False, error="429 Too Many Requests", status_code=429)
        await runtime.call_with_auth_retry(MagicMock(return_value=limited))
        assert c.run_state.rate_limited is True

    async def test_a_listing_cut_off_by_a_rate_limit_marks_the_run(self) -> None:
        from gitlab.exceptions import GitlabListError

        c, runtime = _make_runtime()

        def pages() -> object:
            yield MagicMock()
            raise GitlabListError("429 Too Many Requests", response_code=429)

        runtime.ds_call = AsyncMock(return_value=GitLabResponse(success=True, data=pages()))
        result = await runtime.paged_list(MagicMock(), progress_label="members")
        assert result.success is False
        assert c.run_state.rate_limited is True

    async def test_a_call_under_a_policy_gets_its_budget_and_leaves_the_rate_limit_mark_alone(self) -> None:
        c, runtime = _make_runtime()
        limited = GitLabResponse(success=False, error="429 Too Many Requests", status_code=429)

        async def slow() -> GitLabResponse:
            await asyncio.Event().wait()                  # pending until the budget cancels it
            return limited

        with call_policy(CallPolicy(0.05, lambda: None)):
            await runtime.call_with_auth_retry(MagicMock(return_value=limited))
            timed_out = await asyncio.wait_for(runtime.call_with_auth_retry(slow), 5)
        assert timed_out.success is False and timed_out.status_code == 504
        assert c.run_state.rate_limited is False
        await runtime.call_with_auth_retry(MagicMock(return_value=limited))       # outside the policy: as before
        assert c.run_state.rate_limited is True

    @pytest.mark.parametrize("refreshed", [True, False])
    async def test_no_attempt_after_a_refused_one_starts_once_the_policy_says_stop(self, refreshed: bool) -> None:
        """The retry after a token refresh, and the credential check after a refresh that failed, are attempts too."""
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        c, runtime = self._signed_out(MagicMock(return_value=refused))
        runtime.force_refresh_oauth_token = AsyncMock(return_value=refreshed)
        runtime._cannot_refresh = "no refresh token"
        op = MagicMock(return_value=refused)
        with call_policy(CallPolicy(60.0, lambda: "deadline" if op.call_count else None)), \
                pytest.raises(CallsStopped):
            await runtime.call_with_auth_retry(op)
        assert op.call_count == 1 and c.data_source.get_user.call_count == 0

    async def test_a_call_queued_for_a_worker_does_not_start_past_the_deadline(self) -> None:
        """Every worker is busy; the deadline passes while the call waits for one, so the call never starts."""
        _, runtime = _make_runtime()
        runtime._executor = ThreadPoolExecutor(max_workers=1)
        busy, release = threading.Event(), threading.Event()
        runtime._executor.submit(lambda: (busy.set(), release.wait(5)))
        busy.wait(5)
        past: list[bool] = []
        op = MagicMock(return_value=GitLabResponse(success=True, data=1))
        with call_policy(CallPolicy(60.0, lambda: "deadline" if past else None)):
            call = asyncio.ensure_future(runtime.call_with_auth_retry(op))
            assert await until(lambda: runtime._executor._work_queue.qsize() == 1)   # queued behind the busy worker
            past.append(True)
            release.set()
            with pytest.raises(CallsStopped):
                await call
        assert op.call_count == 0
        runtime._executor.shutdown(wait=True)

    async def test_no_call_starts_under_a_policy_that_says_stop(self) -> None:
        _, runtime = _make_runtime()
        op = MagicMock()
        with call_policy(CallPolicy(60.0, lambda: "deadline")), pytest.raises(CallsStopped) as stopped:
            await runtime.call_with_auth_retry(op)
        assert stopped.value.cause == "deadline" and op.call_count == 0

    def _signed_out(self, confirm: object) -> tuple[MagicMock, object]:
        c, runtime = _make_runtime()
        c.external_client = MagicMock()
        c.external_client.get_client.return_value.get_token.return_value = "old"
        c.data_source = MagicMock(get_user=confirm)
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "OAUTH"}, "credentials": {"access_token": "old"}}
        )
        return c, runtime

    async def test_a_dead_token_with_no_refresh_token_stops_the_run_and_is_counted(self) -> None:
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        c, runtime = self._signed_out(MagicMock(return_value=refused))
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock())
            await runtime.call_with_auth_retry(MagicMock(return_value=refused))
        assert "no refresh token" in str(c.run_state.rejected)
        assert c.run_state.unrefreshable_token == "old"

    async def test_a_token_replaced_while_the_sign_in_was_checked_is_not_rejected(self) -> None:
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        c, runtime = self._signed_out(None)

        def confirm() -> GitLabResponse:
            # Another call installed the owner's new sign-in while this check was in flight.
            c.external_client.get_client.return_value.get_token.return_value = "new"
            return refused

        c.data_source.get_user = confirm
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock())
            await runtime.call_with_auth_retry(MagicMock(return_value=refused))
        assert c.run_state.rejected is None

    async def test_a_rate_limited_check_marks_the_run_and_stops_nothing(self) -> None:
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        limited = GitLabResponse(success=False, error="429 Too Many Requests", status_code=429)
        c, runtime = self._signed_out(MagicMock(return_value=limited))
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock())
            response = await runtime.call_with_auth_retry(MagicMock(return_value=refused))
        assert response is refused
        assert c.run_state.rejected is None
        assert c.run_state.rate_limited is True

    async def test_a_rate_limited_check_for_a_caller_that_opted_out_leaves_the_run_unmarked(self) -> None:
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        limited = GitLabResponse(success=False, error="429 Too Many Requests", status_code=429)
        c, runtime = self._signed_out(MagicMock(return_value=limited))
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=MagicMock())
            response = await runtime.call_with_auth_retry(MagicMock(return_value=refused), flag_rate_limit=False)
        assert response is refused
        assert c.run_state.rejected is None
        assert c.run_state.rate_limited is False

    async def test_an_api_token_is_told_apart_while_the_refresh_service_is_unavailable(self) -> None:
        refused = GitLabResponse(success=False, error="401 Unauthorized", status_code=401)
        c, runtime = self._signed_out(MagicMock(return_value=refused))
        c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "API_TOKEN"}})
        with patch(self._PATCH_PATH) as mock_ss:
            mock_ss.get_token_refresh_service = MagicMock(return_value=None)
            await runtime.call_with_auth_retry(MagicMock(return_value=refused))
        assert "not renewed automatically" in str(c.run_state.rejected)
        assert c.run_state.unrefreshable_token is None
