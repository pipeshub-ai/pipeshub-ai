"""Keep a Slack connector working when its app has token rotation turned on.

With rotation, Slack access tokens expire after about 12 hours. Each comes with a
single-use refresh token, and every refresh returns a new pair. The shared
``TokenRefreshService`` renews them on a schedule; this module covers the cases
the schedule can miss: a token found about to expire when the connector is about
to use it, and a token Slack has already refused. All renewals go through
``TokenRefreshService.refresh_now``, which lets one refresh run at a time per
connector and saves the new access and refresh token together. A retried call
uses the token the renewal produced, never a cached read: a read that was in
flight during the save can leave the old document in the config cache.
"""

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from contextvars import ContextVar
from datetime import timedelta
from typing import Any

from app.config.configuration_service import ConfigurationService
from app.connectors.core.base.error.stream_errors import (
    is_source_outage,
    sanitize_retry_after,
)
from app.connectors.core.base.token_service.oauth_service import (
    OAuthToken,
    RefreshTokenInvalidError,
)
from app.sources.client.resilience import ResiliencePolicy, report_source_throttled
from app.sources.client.slack.slack import SlackClient
from app.sources.external.slack.slack import SlackDataSource
from app.utils.api_call import ApiCallError
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.oauth_errors import RATE_LIMITED_ERROR_CODES

# What Slack answers when an access token has expired or was replaced.
RENEWABLE_ERRORS = frozenset({"token_expired", "invalid_auth"})

# Slack throttles with a real HTTP 429 whose body says "ratelimited" (RATE_LIMITED_ERROR_CODES).
_HTTP_TOO_MANY_REQUESTS = 429

# Shorter than the refresh service's own 10-minute lead, so the schedule normally
# wins and this only runs when the schedule was missed.
RENEW_BEFORE_EXPIRY = timedelta(minutes=5)

# If Slack calls a token invalid this soon after issuing it, a new one won't fare
# better, and renewing on every refused call would hammer oauth.v2.access.
RENEWAL_COOLDOWN_SECONDS = 60

# Rotations happen about every 12 hours, so a handful covers any stale read.
_SUPERSEDED_TOKENS_KEPT = 8

_ROTATING_TOKEN_PREFIX = "xoxe."

RECONNECT_MESSAGE = (
    "Slack no longer accepts PipesHub's saved sign-in for this connector, so its access "
    "could not be renewed. The sign-in was revoked, or the Slack app was reinstalled or "
    "removed. Reconnect Slack from the connector's settings to resume syncing."
)
# Slack doesn't let an app turn token rotation off again, hence the new-app advice.
PASTED_ROTATING_TOKEN_MESSAGE = (
    "The Slack token pasted into this connector has expired. It comes from a Slack app "
    "with token rotation turned on, and a pasted token can't be renewed automatically. "
    "Connect with Slack sign-in (OAuth) where the connector offers it, or create a Slack "
    "app with token rotation left off and paste its token instead."
)

TokenSource = Callable[[], Awaitable[tuple[dict[str, Any], str]]]

# Per task: parallel syncs share one SlackTokenRenewal, and each must read its own call's outcome.
_refresh_failed_transiently: ContextVar[bool] = ContextVar("slack_refresh_failed_transiently", default=False)


def _datasource_for(
    external_client: SlackClient, token: str, executor: Executor | None = None,
) -> SlackDataSource:
    client = external_client.get_client()
    if getattr(client, "get_token", lambda: None)() != token and hasattr(client, "set_token"):
        client.set_token(token)
    return SlackDataSource(external_client, executor=executor)


def _rate_limited(response: Any) -> bool:  # noqa: ANN401 - any SlackResponse-like
    return (
        getattr(response, "success", True) is False
        and (
            getattr(response, "error", None) in RATE_LIMITED_ERROR_CODES
            or getattr(response, "status_code", None) == _HTTP_TOO_MANY_REQUESTS
        )
    )


def _retry_after_seconds(response: Any) -> float | None:  # noqa: ANN401 - any SlackResponse-like
    value = sanitize_retry_after(getattr(response, "retry_after", None))
    return float(value) if value is not None else None


def source_outage(response: Any) -> ApiCallError | None:  # noqa: ANN401 - any SlackResponse-like
    """A failed response whose HTTP status says Slack is rate limiting us or down, as an ApiCallError; else None.

    The data source answers a 429 or 5xx as a failed response, not an exception, so a connection
    test that only reads ``success`` would call an outage a refused token.
    """
    status = getattr(response, "status_code", None)
    if getattr(response, "success", True) is not False or not isinstance(status, int):
        return None
    error = ApiCallError(f"Slack answered HTTP {status}", status, _retry_after_seconds(response))
    return error if is_source_outage(error) else None


class RenewingSlackDataSource:
    """A ``SlackDataSource`` that renews the token and retries once when Slack refuses it.

    With a ``resilience`` policy it also waits out Slack's rate limiting: a 429 is
    retried after its ``Retry-After`` (capped by the policy's ``max_delay``), up to
    the policy's ``max_retries``. Every call takes a slot of the policy's limiter.
    """

    def __init__(
        self,
        datasource: SlackDataSource,
        token: str,
        renewal: "SlackTokenRenewal",
        rebuild: Callable[[str], SlackDataSource],
        resilience: ResiliencePolicy | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._datasource = datasource
        self._token = token
        self._renewal = renewal
        self._rebuild = rebuild
        self._resilience = resilience
        self._logger = logger

    @property
    def access_token(self) -> str:
        """The token this datasource's calls go out with, including after a renewal.

        Downloads need it: the shared client's token can be changed by another call
        while a download waits for its rate-limit slot.
        """
        return self._token

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - proxies any datasource member
        member = getattr(self._datasource, name)
        if not inspect.iscoroutinefunction(member):
            return member

        async def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            policy = self._resilience
            attempt = 0
            while True:
                if policy is not None:
                    await policy.acquire()
                response = await self._call_renewing(name, *args, **kwargs)
                if policy is None or not _rate_limited(response) or attempt >= policy.max_retries:
                    return response
                delay = policy.backoff(attempt, _retry_after_seconds(response))
                report_source_throttled(_HTTP_TOO_MANY_REQUESTS, delay)
                if self._logger:
                    self._logger.warning(
                        "Slack rate-limited %s (Retry-After: %s); retrying in %.1fs (attempt %d of %d)",
                        name, getattr(response, "retry_after", None), delay, attempt + 1, policy.max_retries,
                    )
                await asyncio.sleep(delay)
                attempt += 1

        return call

    async def _call_renewing(self, name: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        response = await getattr(self._datasource, name)(*args, **kwargs)
        if getattr(response, "success", True) is not False:
            return response
        error = getattr(response, "error", None)
        if error not in RENEWABLE_ERRORS:
            return response
        renewed_token = await self._renewal.renew(self._token, error)
        if renewed_token is None:
            return response
        self._datasource = self._rebuild(renewed_token)
        self._token = renewed_token
        return await getattr(self._datasource, name)(*args, **kwargs)


class SlackTokenRenewal:
    """Renews one Slack connector's rotating token through the shared refresh service."""

    def __init__(
        self,
        connector_id: str,
        connector_type: str,
        config_service: ConfigurationService,
        logger: logging.Logger,
        *,
        executor: Executor | None = None,
        resilience: ResiliencePolicy | None = None,
    ) -> None:
        self._executor = executor
        self._resilience = resilience
        self._connector_id = connector_id
        self._connector_type = connector_type
        self._config_service = config_service
        self._logger = logger
        # A refresh token Slack has refused is not sent again, so a sync with
        # hundreds of calls makes one attempt rather than one per call.
        self._rejected_refresh_token: str | None = None
        self._explained_token: str | None = None
        self._last_renewed_at: float | None = None
        # Concurrent calls that all find the token refused must reach one decision:
        # a rejected refresh token rotates nothing, so every caller queued behind
        # the refresh service's lock would otherwise send it again and add a strike.
        self._lock = asyncio.Lock()
        # A cached config read can land after a rotation's save and hand back the
        # old document. Remembering what each token was replaced by keeps that read
        # from putting a spent token back on the shared Slack client.
        self._replaced_by: dict[str, str] = {}

    @property
    def refresh_failed_transiently(self) -> bool:
        """Whether this task's last renewal failed for a reason a later try may not meet.

        The refresh service was down or erroring, so the token Slack refused is not yet final.
        """
        return _refresh_failed_transiently.get()

    async def datasource(
        self, external_client: SlackClient, current_token: TokenSource, *, retry_rate_limits: bool = True,
    ) -> RenewingSlackDataSource:
        """A datasource for the connector's current token, renewed first if it is about to expire.

        ``retry_rate_limits=False`` hands a 429 straight back, for a caller that passes
        Retry-After on instead of waiting it out.
        """
        config, token = await current_token()
        token = self._newest(token)
        if self._expiring(config, token):
            token = await self.renew(token, "token_expiring") or token

        def rebuild(renewed_token: str) -> SlackDataSource:
            return _datasource_for(external_client, renewed_token, self._executor)

        return RenewingSlackDataSource(
            _datasource_for(external_client, token, self._executor), token, self, rebuild,
            resilience=self._resilience if retry_rate_limits else None, logger=self._logger,
        )

    def _newest(self, token: str) -> str:
        for _ in range(_SUPERSEDED_TOKENS_KEPT):
            if token not in self._replaced_by:
                break
            token = self._replaced_by[token]
        return token

    def _record_replacement(self, old: str, new: str) -> str:
        if old != new:
            self._replaced_by[old] = new
            while len(self._replaced_by) > _SUPERSEDED_TOKENS_KEPT:
                self._replaced_by.pop(next(iter(self._replaced_by)))
        return new

    @staticmethod
    def _expiring(config: dict[str, Any], token: str) -> bool:
        credentials = config.get("credentials") or {}
        if token != credentials.get("access_token") or not credentials.get("refresh_token"):
            return False
        try:
            expires_at = OAuthToken.from_dict(credentials).expires_at_epoch
        except (TypeError, ValueError):
            return False
        if expires_at is None:
            return False
        return time.time() + RENEW_BEFORE_EXPIRY.total_seconds() >= expires_at

    async def renew(self, token_in_use: str, reason: str) -> str | None:
        """A newer access token than ``token_in_use``, or None when there is none to use."""
        _refresh_failed_transiently.set(False)
        if not token_in_use.startswith(_ROTATING_TOKEN_PREFIX):
            return None
        async with self._lock:
            return await self._renew_locked(token_in_use, reason)

    async def _renew_locked(self, token_in_use: str, reason: str) -> str | None:
        config = await self._config_service.get_config(
            f"/services/connectors/{self._connector_id}/config"
        ) or {}
        auth = config.get("auth") or {}
        credentials = config.get("credentials") or {}
        refresh_token = credentials.get("refresh_token")

        pasted = token_in_use in (auth.get("apiToken"), auth.get("accessToken"))
        if pasted or not refresh_token:
            self._explain_unrenewable(token_in_use, reason)
            return None

        replacement = self._stored_replacement(config, token_in_use)
        if replacement is not None:
            return replacement
        if refresh_token == self._rejected_refresh_token:
            return None
        if reason == "invalid_auth" and self._renewed_recently():
            return None

        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        refresh_service = startup_service.get_token_refresh_service()
        if refresh_service is None:
            self._logger.warning("Slack token refresh service is not running; cannot renew the Slack token")
            _refresh_failed_transiently.set(True)
            return None

        try:
            new_token = await refresh_service.refresh_now(self._connector_id, self._connector_type, refresh_token)
        except RefreshTokenInvalidError:
            self._rejected_refresh_token = refresh_token
            self._logger.error(RECONNECT_MESSAGE)
            return None
        except Exception as exc:
            log_refresh_failure(self._logger, EVENT_CHECK_FAILED, exc)
            _refresh_failed_transiently.set(True)
            return None
        self._last_renewed_at = time.monotonic()
        self._logger.info("Renewed the Slack token for connector %s (%s)", self._connector_id, reason)
        return self._record_replacement(token_in_use, new_token.access_token)

    async def newer_stored_token(self, token_in_use: str) -> str | None:
        """The stored access token if it has replaced ``token_in_use``. Never refreshes."""
        if not token_in_use.startswith(_ROTATING_TOKEN_PREFIX):
            return None
        config = await self._config_service.get_config(
            f"/services/connectors/{self._connector_id}/config"
        ) or {}
        return self._stored_replacement(config, token_in_use)

    def _stored_replacement(self, config: dict[str, Any], token_in_use: str) -> str | None:
        stored_token = (config.get("credentials") or {}).get("access_token")
        if stored_token and stored_token != token_in_use:
            return self._record_replacement(token_in_use, stored_token)
        return None

    def _renewed_recently(self) -> bool:
        return (
            self._last_renewed_at is not None
            and time.monotonic() - self._last_renewed_at < RENEWAL_COOLDOWN_SECONDS
        )

    def _explain_unrenewable(self, token: str, reason: str) -> None:
        if reason != "token_expired":
            return
        if token == self._explained_token:
            return
        self._explained_token = token
        self._logger.error(PASTED_ROTATING_TOKEN_MESSAGE)
