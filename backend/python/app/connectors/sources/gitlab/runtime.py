"""
Runtime utilities for the GitLab connector.

Responsibilities:
- Dedicated thread-pool lifecycle (creation / shutdown).
- Per-operation wall-clock budget: ``_execute_gitlab_op``.
- OAuth-retry decorator: ``_call_with_auth_retry``.
- Convenience wrappers for sync/async data-source calls: ``_ds_call``, ``_ds_call_async``.
- Page-streaming helper: ``_paged_list``.
- Token refresh plumbing: ``_refresh_token_if_needed``, ``_force_refresh_oauth_token``,
  ``_apply_access_token_to_clients``.
- Auth-error detection: ``_is_auth_error``.
- Rate limits: a refused call waits as long as GitLab asks, off the worker thread, and is sent
  again (``call_with_auth_retry``); answers that say the window is nearly spent hold new calls.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
import random
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from gitlab.exceptions import GitlabAuthenticationError

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.failure_notices import NO_REFRESH_TOKEN
from app.connectors.core.base.token_service.oauth_service import RefreshTokenInvalidError
from app.connectors.core.sync.run_context import get_run_sync_id, note_backoff_wait
from app.sources.client.gitlab.gitlab import (
    GitLabResponse,
    RateLimitSignal,
    clear_rate_limit_signal,
    take_rate_limit_signal,
)
from app.sources.external.gitlab.gitlab_data_source import _status_of as status_of
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import log_skipped_part
from app.utils.request_deadline import deadline_after, person_waits, source_answered

from .constants import (
    GITLAB_CLOUD_URL,
    _AUTH_ERROR_MARKERS,
    _GITLAB_EXECUTOR_MAX_WORKERS,
    _GITLAB_OP_DEFAULT_TIMEOUT_SECONDS,
    _GITLAB_PAGE_BATCH_TIMEOUT_SECONDS,
    _GITLAB_PERSON_RATE_LIMIT_MAX_WAIT_SECONDS,
    _GITLAB_RATE_LIMIT_DEFAULT_WAIT_SECONDS,
    _GITLAB_RATE_LIMIT_MAX_WAIT_SECONDS,
    _GITLAB_RATE_LIMIT_PACE_MAX_SECONDS,
    _GITLAB_RATE_LIMIT_RESERVE,
    _GITLAB_RATE_LIMIT_WINDOW_MAX_SECONDS,
    _GITLAB_SYNC_RATE_LIMIT_MAX_WAIT_SECONDS,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.connectors.sources.gitlab.connector import GitLabConnector


# A rate-limit window is minutes, or an hour on a self-managed instance. A reset farther away than this is not a window.
_MAX_PLAUSIBLE_RESET_SECONDS = _GITLAB_RATE_LIMIT_WINDOW_MAX_SECONDS


class CallsStopped(BaseException):
    """Raised instead of a call made under a ``CallPolicy`` whose ``stop`` gives a reason. A ``BaseException``, as a
    cancellation is, so the record builders' ``except Exception`` cannot turn it into one failed item and go on."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class CallPolicy:
    """Rules for every call made inside ``call_policy``: at most ``timeout`` seconds an attempt, the run's
    rate-limit mark left alone, and no call once ``stop()`` gives a reason."""

    timeout: float
    stop: Callable[[], str | None]


_CALL_POLICY: ContextVar[CallPolicy | None] = ContextVar("gitlab_call_policy", default=None)


@contextmanager
def call_policy(policy: CallPolicy) -> Iterator[None]:
    token = _CALL_POLICY.set(policy)
    try:
        yield
    finally:
        _CALL_POLICY.reset(token)


_TOO_MANY = HttpStatusCode.TOO_MANY_REQUESTS.value


def _number(value: object) -> float | None:
    """``value`` when it is a real number (a test's MagicMock answer is not)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def is_rate_limited(response: object) -> bool:
    """A 429, or a 403 that GitLab sent with rate-limit headers (the data source sets ``retry_after`` only then)."""
    status = getattr(response, "status_code", None)
    if status == _TOO_MANY:
        return True
    return status == HttpStatusCode.FORBIDDEN.value and _number(getattr(response, "retry_after", None)) is not None


def _with_signal(response: GitLabResponse, signal: RateLimitSignal | None) -> GitLabResponse:
    """``response`` with what the last REST answer of the call said about the rate limit."""
    if signal is None:
        return response
    update: dict[str, Any] = {}
    if response.rate_limit_remaining is None and signal.remaining is not None:
        update["rate_limit_remaining"] = signal.remaining
        update["rate_limit_reset_in"] = signal.reset_in
    if not response.success and response.retry_after is None and signal.wait is not None:
        update["retry_after"] = signal.wait
    return response.model_copy(update=update) if update else response


def _fits_a_waiting_person(seconds: float) -> bool:
    waits = person_waits()
    return waits is None or seconds < waits


class _RateLimitWaits:
    """The rate-limit waits of one logical call: at most ``cap`` seconds in all."""

    def __init__(self, runtime: "RuntimeHelper", label: str, cap: float | None = None) -> None:
        self.rt = runtime
        self.label = label
        if person_waits() is not None:
            cap = min(cap if cap is not None else math.inf, _GITLAB_PERSON_RATE_LIMIT_MAX_WAIT_SECONDS)
        self.cap = cap if cap is not None else (
            _GITLAB_SYNC_RATE_LIMIT_MAX_WAIT_SECONDS if get_run_sync_id() is not None
            else _GITLAB_RATE_LIMIT_MAX_WAIT_SECONDS
        )
        self.waited = 0.0
        self.refusals = 0

    async def hold(self) -> None:
        """Wait while the connector holds its calls, as far as this call may wait. A call that may not wait out
        the whole hold is sent anyway: GitLab's own answer says how long the limit lasts, which the hold guessed."""
        held = min(self.rt.held_for(), self.cap - self.waited)
        if held > 0 and _fits_a_waiting_person(held):
            await self.rt.wait_rate_limit(held)
            self.waited += held

    async def after_refusal(self, asked: float | None) -> float | None:
        """Wait out one refusal. Returns None when the call may go again, else the wait GitLab asked for."""
        self.refusals += 1
        if asked is None or (asked <= 0 and self.refusals > 1):
            # No date, or a reset that looks passed while GitLab still refuses (clock skew): back off, never spin.
            asked = _GITLAB_RATE_LIMIT_DEFAULT_WAIT_SECONDS * 2 ** (self.refusals - 1)
        # +1 to 2 s: the reset is in whole seconds, and the spread keeps concurrent calls off the same tick.
        wait = asked + random.uniform(1.0, 2.0)
        self.rt.hold_calls(min(wait, _GITLAB_RATE_LIMIT_PACE_MAX_SECONDS))
        if self.waited + wait > self.cap or not _fits_a_waiting_person(wait):
            self.rt.logger.warning(
                "gitlab.rate_limit.gave_up",
                extra={"op": self.label, "wait_s": round(asked), "waited_s": round(self.waited),
                       "max_wait_s": round(self.cap), "refusals": self.refusals},
            )
            return asked
        self.rt.logger.warning(
            "gitlab.rate_limit.wait",
            extra={"op": self.label, "wait_s": round(wait), "waited_s": round(self.waited), "refusals": self.refusals},
        )
        await self.rt.wait_rate_limit(wait)
        self.waited += wait
        return None


class RuntimeHelper:
    """
    Handles all low-level GitLab API invocation plumbing for ``GitLabConnector``.

    Created once per connector instance (inside ``GitLabConnector.__init__``).
    Reads/writes connector state through ``self.c`` to avoid duplicating attribute
    storage.
    """

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

        # Dedicated thread pool — isolates python-gitlab blocking calls from
        # the shared loop executor so a hung GitLab instance only stalls
        # this connector's GitLab work.
        self._executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=_GITLAB_EXECUTOR_MAX_WORKERS,
            thread_name_prefix=f"gitlab-{connector.connector_id[:8]}",
        )
        # Expose on the connector so _paged_list and _execute_gitlab_op
        # can reference it from inside the connector too.
        connector._gitlab_executor = self._executor

        # Single-flight guard for reactive OAuth refresh. GitLab rotates
        # refresh tokens (single-use): when N concurrent calls all hit 401 —
        # e.g. the backfill's whole fan-out after token expiry — each would
        # otherwise call refresh_now with the same soon-stale refresh token.
        # The first wins; the rest burn invalid_grant failures, and three of
        # those in a row deactivate the connector (token_refresh_service's
        # consecutive-rejection counter). With this lock, one task refreshes
        # and the rest just apply the rotated token.
        self._token_refresh_lock = asyncio.Lock()
        # Why the last refresh could not renew the token, None when that may pass.
        self._cannot_refresh: str | None = None
        # Until when (monotonic) new calls hold: a refusal or a nearly spent window ends there. Shared by every
        # call of this connector, so they do not each spend a request to learn that the limit is reached.
        self._calls_held_until = 0.0
        # Until when (monotonic) an answer said the account has no requests left in this window: no call can
        # succeed before then, whatever it asks for. Narrower than ``_calls_held_until``, which also covers a nearly
        # spent window and a refusal of one endpoint.
        self._quota_spent_until = 0.0
        self._monotonic: Callable[[], float] = time.monotonic
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    # ------------------------------------------------------------------
    # Rate limits
    # ------------------------------------------------------------------

    def held_for(self) -> float:
        return max(0.0, self._calls_held_until - self._monotonic())

    def hold_calls(self, seconds: float) -> None:
        self._calls_held_until = max(self._calls_held_until, self._monotonic() + seconds)

    async def wait_rate_limit(self, seconds: float) -> None:
        note_backoff_wait(seconds)
        await self._sleep(seconds)

    def _note_rate_limit_headers(self, response: object) -> None:
        """Hold new calls until the window resets once an answer says it is nearly spent."""
        self._note_window(
            _number(getattr(response, "rate_limit_remaining", None)),
            _number(getattr(response, "rate_limit_reset_in", None)),
        )

    def paused_for(self) -> float | None:
        """Seconds until the account's request window resets while an answer said none are left, else None."""
        left = self._quota_spent_until - self._monotonic()
        return left if left > 0 else None

    def paused_until(self) -> float | None:
        """``paused_for`` as an epoch time (``time.time()`` scale), else None."""
        left = self.paused_for()
        return None if left is None else time.time() + left

    def _note_spent(self, remaining: float | None, reset_in: float | None) -> None:
        """Arm or lift the quota-spent pause from what one answer said about the window.

        Nothing left: pause until the window's reset, never longer than a window can last (``_MAX_PLAUSIBLE_RESET``);
        a reset that is missing, not a number, not positive or farther than that (a millisecond epoch, a skewed clock)
        gives the default wait instead. Requests left: whatever paused before is over.
        """
        if remaining is None:
            return
        if remaining > 0:
            self._quota_spent_until = 0.0
            return
        plausible = reset_in is not None and math.isfinite(reset_in) and 0 < reset_in <= _MAX_PLAUSIBLE_RESET_SECONDS
        wait = reset_in if plausible else _GITLAB_RATE_LIMIT_DEFAULT_WAIT_SECONDS
        self._quota_spent_until = max(self._quota_spent_until, self._monotonic() + wait)

    def note_rate_limit(self, signal: RateLimitSignal | None) -> None:
        """Take in what a call made outside the runtime (an attachment download) learned about the rate limit."""
        if signal is not None:
            self._note_window(signal.remaining, signal.reset_in)

    def _note_window(self, remaining: float | None, reset_in: float | None) -> None:
        self._note_spent(remaining, reset_in)
        if remaining is None or reset_in is None or remaining > _GITLAB_RATE_LIMIT_RESERVE:
            return
        hold = min(reset_in + 1.0, _GITLAB_RATE_LIMIT_PACE_MAX_SECONDS)
        if self.held_for() < hold:
            self.logger.info("gitlab.rate_limit.pace", extra={"remaining": int(remaining), "hold_s": round(hold)})
            self.hold_calls(hold)

    # ------------------------------------------------------------------
    # Executor lifecycle
    # ------------------------------------------------------------------

    def shutdown(self, wait: bool = False) -> None:
        """Shut down the dedicated thread pool.

        ``wait=False`` abandons in-flight threads rather than blocking
        cleanup — mirroring the original connector.cleanup() behaviour.
        """
        self._executor.shutdown(wait=wait, cancel_futures=not wait)

    # ------------------------------------------------------------------
    # Auth-error detection
    # ------------------------------------------------------------------

    @staticmethod
    def _is_auth_error_exc(exc: BaseException) -> bool:
        """True when an exception is a python-gitlab authentication error."""
        return isinstance(exc, GitlabAuthenticationError)

    @staticmethod
    def _is_auth_error(response: GitLabResponse | None) -> bool:
        """True when a failed ``GitLabResponse`` indicates an OAuth auth failure.

        The HTTP status decides whenever the response carries one. Only a
        response without a status (e.g. a failure part-way through a paged
        listing) falls back to substring matching on the error text, which can
        mention "401" in a project id or upload URL on an unrelated failure.
        """
        if response is None or response.success:
            return False
        if response.status_code is not None:
            return response.status_code == HttpStatusCode.UNAUTHORIZED.value
        err = (response.error or "").lower()
        return any(marker in err for marker in _AUTH_ERROR_MARKERS)

    # ------------------------------------------------------------------
    # Token refresh
    # ------------------------------------------------------------------

    def _apply_access_token_to_clients(self, access_token: str) -> None:
        """Push a refreshed access token to the REST SDK and the GraphQL bearer token."""
        if not access_token:
            return
        c = self.c
        if c.external_client:
            internal_client = c.external_client.get_client()
            if internal_client.get_token() != access_token:
                internal_client.set_token(access_token)
        if c.data_source is not None:
            c.data_source.token = access_token

    async def refresh_token_if_needed(self) -> bool:
        """Sync the active client token from etcd when the background refresher has rotated it.

        No-op for ``API_TOKEN`` auth (PATs do not expire via OAuth).  For OAuth,
        compares the currently-held token against etcd and calls
        ``_apply_access_token_to_clients`` only when they differ. Returns False when the stored
        token could not be read or installed, so a caller that just refreshed does not retry the old one.
        """
        c = self.c
        if not c.external_client:
            return True
        try:
            config_path = f"/services/connectors/{c.connector_id}/config"
            config = await c.config_service.get_config(config_path)
            if not config:
                return False
            auth_type = (config.get("auth") or {}).get("authType", "OAUTH")
            if auth_type == "API_TOKEN":
                return True
            fresh_token = (config.get("credentials") or {}).get("access_token", "")
            if not fresh_token:
                return False
            current_token = c.external_client.get_client().get_token()
            if current_token != fresh_token:
                self.logger.debug("Updating GitLab client with refreshed OAuth token")
                self._apply_access_token_to_clients(fresh_token)
            return True
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.warning("Could not refresh GitLab token: %s", e)
            return False

    def _get_refresh_kwargs(self, c: "GitLabConnector") -> dict:
        """EE override: add org_id= to the refresh_now call for scoped etcd key paths."""
        return {}

    async def force_refresh_oauth_token(self) -> bool:
        """Trigger an OAuth refresh via the central ``TokenRefreshService`` and sync
        the SDK with the rotated access token.

        Used reactively when a GitLab API call returns 401, so we do not wait for
        the background refresher to catch up.  No-op for ``API_TOKEN`` auth.
        Returns ``True`` when the client ends up holding a fresh token — whether
        this call performed the refresh or a concurrent one already had.

        Single-flight: concurrent 401s queue on ``_token_refresh_lock``. A waiter
        that finds the client holding a different token than it did on entry
        returns straight away — somebody refreshed while it queued. Only if the
        client is unchanged does it look at etcd, apply a token the background
        refresher rotated behind the client's back, or refresh for real.
        """
        c = self.c
        self._cannot_refresh = None
        try:
            from app.connectors.core.base.token_service.startup_service import (
                startup_service,
            )

            # Snapshot BEFORE queuing on the lock. The winner ends its critical
            # section by pushing the rotated token into the client, so a waiter
            # that only compares etcd against the client finds them equal and
            # refreshes again. Worse than pointless: TokenRefreshService already
            # serialises per connector and hands a waiter the winner's token for
            # free when the token it passes is stale — re-reading config inside
            # this lock passes a *fresh* token instead, defeating that
            # short-circuit and turning N concurrent 401s into N provider
            # refreshes. Comparing against the value held on entry is what
            # actually detects "somebody refreshed while we waited".
            token_at_entry = (
                c.external_client.get_client().get_token() if c.external_client else None
            )
            async with self._token_refresh_lock:
                current_token = (
                    c.external_client.get_client().get_token() if c.external_client else None
                )
                if token_at_entry and current_token and current_token != token_at_entry:
                    self.logger.info(
                        "GitLab token was refreshed while this 401 waited; reusing it."
                    )
                    return True

                config_path = f"/services/connectors/{c.connector_id}/config"
                config = await c.config_service.get_config(config_path)
                if not config:
                    self.logger.error("Connector config not found; cannot refresh GitLab token.")
                    return False

                auth_config = config.get("auth", {}) or {}
                if auth_config.get("authType", "OAUTH") == "API_TOKEN":
                    self.logger.debug("API_TOKEN auth does not use OAuth refresh.")
                    self._cannot_refresh = "an access token is not renewed automatically"
                    return False

                stored_access_token = (config.get("credentials") or {}).get("access_token", "")
                if stored_access_token and current_token and stored_access_token != current_token:
                    self.logger.info(
                        "GitLab token already rotated by a concurrent refresh; applying it."
                    )
                    self._apply_access_token_to_clients(stored_access_token)
                    return True

                refresh_token = (config.get("credentials") or {}).get("refresh_token")
                if not refresh_token:
                    self.logger.warning("No refresh token in connector config; cannot refresh GitLab token.")
                    self._cannot_refresh = NO_REFRESH_TOKEN
                    return False

                # Only now: a token that is never renewed is told apart even while the service is unavailable.
                refresh_service = startup_service.get_token_refresh_service()
                if not refresh_service:
                    self.logger.error("Token refresh service unavailable; cannot refresh GitLab token.")
                    return False

                connector_type = (
                    c.connector_name.value if hasattr(c.connector_name, "value") else str(c.connector_name)
                )
                await refresh_service.refresh_now(
                    c.connector_id, connector_type, refresh_token, **self._get_refresh_kwargs(c)
                )
                if not await self.refresh_token_if_needed():
                    # Refreshed, but the client still holds the old token: retrying would read its 401 as a refusal.
                    self.logger.error("GitLab token was refreshed but could not be installed; not retrying with the old one.")
                    return False
                return True
        except RefreshTokenInvalidError as e:
            log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
            self._cannot_refresh = "GitLab also rejected the refresh token"
            return False
        except SecretUnavailable:
            raise
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
            return False

    async def _note_rejected_credentials(
        self, response: GitLabResponse, why: str | None, *, flag_rate_limit: bool = True,
    ) -> None:
        """Mark the run as signed out, once a second call is refused too: one endpoint's 401 is
        not enough to stop a sync. GitLab does not say whether a token was revoked or is wrong."""
        c = self.c
        if why is None or c.run_state.rejected is not None or c.data_source is None:
            return
        sent_with = self._current_token()
        confirm = await self._execute_gitlab_op(lambda: c.data_source.get_user(), op_label="confirm credentials")
        if confirm.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value:
            # The caller gets the original 401, which does not show the limit that cut the check short.
            if flag_rate_limit and person_waits() is None:
                c.run_state.rate_limited = True
            return
        if not self._is_auth_error(confirm):
            return
        if self._current_token() != sent_with:
            # A new sign-in was installed while the check ran; the next call uses it.
            return
        self.logger.warning(
            "GitLab rejected the connector's credentials (HTTP 401: %s) and they cannot be renewed (%s). The token "
            "was revoked, expired or is wrong, or its OAuth app was removed. The sync stops until the connector is "
            "reconnected.", response.error, why,
        )
        c.run_state.reject(
            f"GitLab rejected this connector's sign-in ({why}). It may have been revoked or expired, or the OAuth "
            "app may have been removed. Syncing stopped and nothing was removed. Reconnect it, or replace its "
            "token, in the connector's settings; if that fails, check the OAuth app in GitLab.",
            unrefreshable_token=sent_with if why == NO_REFRESH_TOKEN else None,
        )

    # ------------------------------------------------------------------
    # Core invocation
    # ------------------------------------------------------------------

    async def _execute_gitlab_op(
        self,
        op: Callable[[], GitLabResponse | Awaitable[GitLabResponse]],
        *,
        timeout: float | None = None,
        op_label: str | None = None,
    ) -> GitLabResponse:
        """Run a GitLab data-source op without blocking the event loop.

        Sync ops run on the connector's dedicated ``_executor`` (not the
        loop's shared default pool) so a hung GitLab instance can only stall
        this connector's work.

        ``timeout`` is a wall-clock budget applied to the entire logical call.
        On expiry the coroutine is cancelled and ``success=False`` is returned
        so the caller's fallback logic (creator permissions, skip-and-continue)
        takes over.  The worker thread itself is left to unwind via
        python-gitlab's per-request timeout; we cannot cancel it.
        """
        budget = timeout if timeout is not None else _GITLAB_OP_DEFAULT_TIMEOUT_SECONDS
        policy = _CALL_POLICY.get()
        if policy is not None:          # every attempt: the first, the one after a refresh, the credential check
            cause = policy.stop()
            if cause:
                raise CallsStopped(cause)
            budget = min(budget, policy.timeout)
        waits = person_waits()
        if waits is not None:
            budget = min(budget, waits)
        label = op_label or getattr(op, "__name__", "<gitlab op>")

        if inspect.iscoroutinefunction(op):
            async def _async_op() -> GitLabResponse:
                return await op()  # type: ignore[misc]
            coro: Awaitable[GitLabResponse] = _async_op()
        else:
            def _invoke_sync_op() -> GitLabResponse:
                # Checked again where the op starts: it may have waited in the executor's queue past the deadline.
                cause = policy.stop() if policy is not None else None
                if cause:
                    raise CallsStopped(cause)
                clear_rate_limit_signal()
                outcome = op()
                if inspect.isawaitable(outcome):
                    raise RuntimeError(
                        "GitLab sync op returned a coroutine; use _ds_call_async instead."
                    )
                # Read in this thread: the session recorded the headers python-gitlab does not hand back.
                signal = take_rate_limit_signal()
                if isinstance(outcome, GitLabResponse):
                    return _with_signal(outcome, signal)
                return outcome  # type: ignore[return-value]
            loop = asyncio.get_running_loop()
            # Runs in a copy of this task's context, so a line logged in the worker keeps the bound ids.
            # The deadline, set before the op queues for a worker, is read by the client's ``send``: a thread cannot be
            # cancelled, so it stops asking by itself.
            with deadline_after(waits):
                context = contextvars.copy_context()
            coro = loop.run_in_executor(self._executor, context.run, _invoke_sync_op)

        try:
            response = await asyncio.wait_for(coro, timeout=budget)
            if getattr(response, "success", None) is True:
                source_answered()
            return response
        except asyncio.TimeoutError:
            self.logger.warning(
                "GitLab op %s exceeded %.0fs wall-clock budget; abandoning the "
                "in-flight worker and returning success=False. "
                "Increase the budget or narrow sync_filters if this fires under normal load.",
                label,
                budget,
            )
            return GitLabResponse(
                success=False,
                data=None,
                error=f"GitLab op timed out after {budget:.0f}s",
                status_code=HttpStatusCode.GATEWAY_TIMEOUT.value,
            )

    async def call_with_auth_retry(
        self,
        op: Callable[[], GitLabResponse | Awaitable[GitLabResponse]],
        *,
        timeout: float | None = None,
        op_label: str | None = None,
        flag_rate_limit: bool = True,
        max_rate_limit_wait: float | None = None,
    ) -> GitLabResponse:
        """Run a GitLab data-source op; on a 401-style failure, refresh the OAuth
        token once and retry; on a rate limit, wait as long as GitLab asks and send it again.

        ``timeout`` applies independently to each attempt — a stuck first call
        that triggers a refresh-and-retry still gets the full budget on retry. A
        rate-limit wait is not an attempt: it runs here, on the event loop, and
        counts against ``_RateLimitWaits.cap`` (longer inside a sync run, ``max_rate_limit_wait`` when given) instead.
        A 429 that outlasts that cap marks the run rate-limited, so it sends no notice for what the limit cut off.
        ``flag_rate_limit=False`` leaves that mark alone: the deleted-item check handles a 429 itself
        and must not silence the run's notices.
        Inside ``call_policy`` the call is sent once (the policy's owner paces and waits itself), the mark is left
        alone, and each attempt keeps the policy's budget and stop rule.
        """
        if _CALL_POLICY.get() is not None:
            return await self._call_with_auth_retry(op, timeout=timeout, op_label=op_label, flag_rate_limit=False)
        waits = _RateLimitWaits(self, op_label or getattr(op, "__name__", "<gitlab op>"), max_rate_limit_wait)
        while True:
            await waits.hold()
            response = await self._call_with_auth_retry(
                op, timeout=timeout, op_label=op_label, flag_rate_limit=flag_rate_limit,
            )
            self._note_rate_limit_headers(response)
            if not is_rate_limited(response):
                return response
            asked = await waits.after_refusal(_number(getattr(response, "retry_after", None)))
            if asked is not None:
                if isinstance(response, GitLabResponse) and response.retry_after is None:
                    response = response.model_copy(update={"retry_after": asked})
                break
        if flag_rate_limit and person_waits() is None:
            self.c.run_state.rate_limited = True
        return response

    async def _call_with_auth_retry(
        self,
        op: Callable[[], GitLabResponse | Awaitable[GitLabResponse]],
        *,
        timeout: float | None,
        op_label: str | None,
        flag_rate_limit: bool = True,
    ) -> GitLabResponse:
        token_sent = self._current_token()
        response = await self._execute_gitlab_op(op, timeout=timeout, op_label=op_label)
        if not self._is_auth_error(response):
            return response

        if token_sent and self._current_token() != token_sent:
            # Sent with the old token, answered after another call had refreshed it.
            self.logger.info("GitLab token was refreshed while this call was in flight; retrying with it.")
            return await self._execute_gitlab_op(op, timeout=timeout, op_label=op_label)

        self.logger.info("GitLab API returned auth error; refreshing OAuth token and retrying once.")
        if not await self.force_refresh_oauth_token():
            await self._note_rejected_credentials(response, self._cannot_refresh, flag_rate_limit=flag_rate_limit)
            return response
        source_answered()  # the refresh took its own time; the call it was for gets the full wait
        response = await self._execute_gitlab_op(op, timeout=timeout, op_label=op_label)
        if self._is_auth_error(response):
            await self._note_rejected_credentials(response, "also after a token refresh", flag_rate_limit=flag_rate_limit)
        return response

    def _current_token(self) -> str | None:
        client = self.c.external_client
        return client.get_client().get_token() if client else None

    async def ds_call(
        self,
        method: Callable[..., GitLabResponse],
        /,
        *args: Any,
        _gitlab_timeout: float | None = None,
        _flag_rate_limit: bool = True,
        _max_rate_limit_wait: float | None = None,
        **kwargs: Any,
    ) -> GitLabResponse:
        """Run a synchronous ``GitLabDataSource`` method with OAuth retry on 401.

        ``_gitlab_timeout`` lets callers override the default wall-clock budget
        for a single logical call (e.g. give a large membership sweep more
        headroom than a simple ``get_user`` lookup).  Underscore prefix avoids
        collision with python-gitlab kwargs. ``_flag_rate_limit=False``: see ``call_with_auth_retry``.
        """
        def op() -> GitLabResponse:
            return method(*args, **kwargs)

        return await self.call_with_auth_retry(
            op,
            timeout=_gitlab_timeout,
            op_label=getattr(method, "__name__", None),
            flag_rate_limit=_flag_rate_limit,
            max_rate_limit_wait=_max_rate_limit_wait,
        )

    async def ds_call_async(
        self,
        method: Callable[..., Awaitable[GitLabResponse]],
        /,
        *args: Any,
        _gitlab_timeout: float | None = None,
        _flag_rate_limit: bool = True,
        **kwargs: Any,
    ) -> GitLabResponse:
        """Run an async ``GitLabDataSource`` method (e.g. GraphQL) with OAuth retry."""
        async def op() -> GitLabResponse:
            return await method(*args, **kwargs)

        return await self.call_with_auth_retry(
            op,
            timeout=_gitlab_timeout,
            op_label=getattr(method, "__name__", None),
            flag_rate_limit=_flag_rate_limit,
        )

    async def paged_list(
        self,
        method: Callable[..., GitLabResponse],
        /,
        *args: Any,
        progress_label: str,
        progress_every: int = 500,
        **kwargs: Any,
    ) -> GitLabResponse:
        """Stream a ``list_*`` operation page-by-page and log INFO progress.

        Replaces ``get_all=True`` on large sweeps.  With ``get_all=True``
        python-gitlab materialises every page inside one blocking call with no
        log output — on a large EE tenant that can take an hour and look
        indistinguishable from a hang.

        This helper asks the SDK for a ``GitlabList`` iterator and drains it
        in batches of ``progress_every`` items off-loop, emitting one INFO
        line per batch so the operator can see forward motion.

        Returns a ``GitLabResponse`` whose ``data`` is a fully-materialised
        list.  On a mid-iteration failure, returns the partial list under
        ``success=False`` so the caller can distinguish "scan aborted midway"
        from "scan completed and found nothing".
        """
        iter_res = await self.ds_call(method, *args, iterator=True, **kwargs)
        if not iter_res.success or iter_res.data is None:
            return iter_res

        paged_iter = iter(iter_res.data)
        items: list[Any] = []

        def _drain(it: Any, n: int) -> tuple[list[Any], bool, Exception | None, RateLimitSignal | None]:
            # The signal is the last page's, refused or not: a page that says the window is nearly spent
            # holds the next one.
            out: list[Any] = []
            clear_rate_limit_signal()
            for _ in range(n):
                try:
                    with deadline_after(person_waits()):
                        out.append(next(it))
                    source_answered()
                except StopIteration:
                    return out, True, None, take_rate_limit_signal()
                except Exception as e:
                    return out, True, e, take_rate_limit_signal()
            return out, False, None, take_rate_limit_signal()

        waits = _RateLimitWaits(self, progress_label)
        loop = asyncio.get_running_loop()
        while True:
            # On the event loop, outside the batch's wall-clock budget: a hold is not GitLab being slow.
            await waits.hold()
            left = person_waits()
            # While a person waits, each item is a batch: a batch over several pages would not see that they keep coming.
            size, budget = (
                (progress_every, _GITLAB_PAGE_BATCH_TIMEOUT_SECONDS) if left is None
                else (1, min(_GITLAB_PAGE_BATCH_TIMEOUT_SECONDS, left))
            )
            try:
                batch, done, err, signal = await asyncio.wait_for(
                    loop.run_in_executor(
                        self._executor, contextvars.copy_context().run, _drain, paged_iter, size
                    ),
                    timeout=budget,
                )
            except asyncio.TimeoutError:
                self.logger.warning(
                    "%s: page batch exceeded %.0fs wall-clock budget after %s items; "
                    "abandoning the worker thread. Increase the budget or narrow sync_filters.",
                    progress_label,
                    budget,
                    len(items),
                )
                return GitLabResponse(
                    success=False,
                    data=items,
                    error=f"GitLab page batch timed out after {budget:.0f}s",
                    status_code=None if left is None else HttpStatusCode.GATEWAY_TIMEOUT.value,
                )

            items.extend(batch)
            if signal is not None:
                self._note_window(signal.remaining, signal.reset_in)
            if items:
                self.logger.debug("%s: fetched %s so far", progress_label, len(items))
            status = getattr(err, "response_code", None)
            limited = err is not None and (
                status == _TOO_MANY
                or (status == HttpStatusCode.FORBIDDEN.value and signal is not None and signal.wait is not None)
            )
            # python-gitlab keeps its place on a failed page: the next drain asks for the same page again.
            if limited and await waits.after_refusal(signal.wait if signal is not None else None) is None:
                continue
            if err is not None:
                log_skipped_part(self.logger, err, "%s: error after %s items: %s", progress_label, len(items), err)
                if getattr(err, "response_code", None) == HttpStatusCode.TOO_MANY_REQUESTS.value and person_waits() is None:
                    self.c.run_state.rate_limited = True
                failed = GitLabResponse(success=False, data=items, error=str(err))
                if person_waits() is not None:  # for the words the person reads
                    failed.status_code = _TOO_MANY if limited else status_of(err)
                    failed.retry_after = signal.wait if limited and signal is not None else None
                return failed
            if done:
                break

        self.logger.debug("%s: complete, total=%s", progress_label, len(items))
        return GitLabResponse(success=True, data=items)
