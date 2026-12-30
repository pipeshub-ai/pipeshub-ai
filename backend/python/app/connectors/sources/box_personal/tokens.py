"""The Box Personal connector's access token: read from the stored sign-in, renewed only by the platform.

Box access tokens last an hour. Each refresh token is single use: every refresh returns a new pair, and the old
refresh token is spent. Two refreshers holding the same token race, and the loser's ``invalid_grant`` counts towards
switching the connector off. So nothing here posts to Box's token endpoint. A renewal goes through
``TokenRefreshService.refresh_now``, which holds the per-connector lock in this process and the cluster lock across
processes, adopts a token another refresher already stored, and saves the new pair before it returns. Callers in this
process that hit a 401 with the same token share one renewal (``renew``).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    RenewalUnavailableError,
)
from app.connectors.core.base.token_service.oauth_service import (
    OAuthToken,
    RefreshTokenInvalidError,
)
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.error_class import failure_reason

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

    from app.config.configuration_service import ConfigurationService

SIGN_IN_AGAIN = (
    "Box no longer accepts this connector's sign-in: it was revoked, or it expired after going unused. "
    "Sign in to Box again from the connector's settings to resume syncing."
)
NOT_SIGNED_IN = "This connector is not signed in to Box. Sign in to Box from the connector's settings."


def _token_service():  # noqa: ANN202 - the platform's TokenRefreshService, imported late (it imports the app)
    from app.connectors.core.base.token_service.startup_service import startup_service

    return startup_service.get_token_refresh_service()


class BoxTokens:
    """The access token this connector's Box client sends, and its renewal.

    ``install`` puts a token into the client; it is called with every token this keeper adopts.
    """

    def __init__(
        self,
        connector_id: str,
        connector_type: str,
        config_service: ConfigurationService,
        logger: logging.Logger,
        install: Callable[[str], None],
    ) -> None:
        self._connector_id = connector_id
        self._connector_type = connector_type
        self._config_service = config_service
        self._logger = logger
        self._install = install
        self._lock = asyncio.Lock()
        self.access_token: str | None = None

    @property
    def _config_path(self) -> str:
        return f"/services/connectors/{self._connector_id}/config"

    async def _stored_credentials(self) -> dict:
        # Uncached: a read in flight while another process saved a new pair can leave the old one in the cache.
        config = await self._config_service.get_config(self._config_path, use_cache=False, raise_on_error=True)
        credentials = (config or {}).get("credentials")
        return credentials if isinstance(credentials, dict) else {}

    def _adopt(self, access_token: str) -> str:
        if access_token != self.access_token:
            self._install(access_token)
            self.access_token = access_token
        return access_token

    async def load(self) -> str:
        """Install the stored access token, renewing it first when it has expired. Run before each sync."""
        # Under the renewal's lock: a read that began before a renewal must not put the older token back after it.
        async with self._lock:
            credentials = await self._stored_credentials()
            access_token = credentials.get("access_token")
            if not access_token:
                raise ReconnectRequiredError(NOT_SIGNED_IN)
            self._adopt(access_token)
        if _expired(credentials):
            return await self.renew(access_token)
        return access_token

    async def renew(self, rejected: str | None) -> str:
        """A token to use instead of ``rejected``, which Box refused (401) or which has expired.

        Callers that were refused the same token wait for one renewal and share its token. A token stored since
        (the platform's scheduled refresh, or another process) is adopted without a refresh. Raises
        ``ReconnectRequiredError`` when Box refuses the refresh token, or none is stored, and
        ``RenewalUnavailableError`` when the refresh failed for a reason that may pass.
        """
        async with self._lock:
            if self.access_token and self.access_token != rejected:
                return self.access_token
            credentials = await self._stored_credentials()
            stored = credentials.get("access_token")
            if stored and stored != rejected and not _expired(credentials):
                self._logger.info("box_personal.token.adopted_stored")
                return self._adopt(stored)
            refresh_token = credentials.get("refresh_token")
            if not refresh_token:
                raise ReconnectRequiredError(SIGN_IN_AGAIN)
            service = _token_service()
            if service is None:
                raise RenewalUnavailableError("the sign-in could not be renewed just now (the refresh service is not running)")
            try:
                token: OAuthToken = await service.refresh_now(self._connector_id, self._connector_type, refresh_token)
            except RefreshTokenInvalidError as e:
                log_refresh_failure(self._logger, EVENT_CHECK_FAILED, e)
                raise ReconnectRequiredError(SIGN_IN_AGAIN) from e
            except Exception as e:
                # The token endpoint's error can name its URL and the client: only the reason's shape goes on.
                raise RenewalUnavailableError(f"the sign-in could not be renewed just now ({failure_reason(e)})") from e
            renewed = getattr(token, "access_token", None)
            if not renewed or renewed == rejected:
                raise ReconnectRequiredError(SIGN_IN_AGAIN)
            self._logger.info("box_personal.token.renewed")
            return self._adopt(renewed)


def _expired(credentials: dict) -> bool:
    try:
        return OAuthToken.from_dict(credentials).is_expired
    except Exception:
        # An unreadable expiry is left to Box: a 401 renews it.
        return False
