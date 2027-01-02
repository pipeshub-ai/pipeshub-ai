"""
Token Refresh Service
Handles automatic token refresh for OAuth connectors
"""

import asyncio
import hashlib
import logging
import os
import time
import weakref
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.connectors.core.base.token_service.oauth_service import OAuthProvider

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    delete_config_confirmed,
    update_config_changed,
)
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.token_service.oauth_service import (
    OAuthToken,
    RefreshConfigError,
    RefreshTokenInvalidError,
)
from app.connectors.core.base.token_service.refresh_store import (
    cancel_and_wait,
    finish_before_cancel,
)
from app.connectors.core.constants import (
    AuthFieldKeys,
    ConnectorRequestKeys,
    ConnectorStateKeys,
    OAuthConfigKeys,
)
from app.connectors.services.kafka_service import KafkaService
from app.core.org_context import spawn_detached, spawn_in_request
from app.core.org_jobs import for_each_org
from app.services.cache.invalidation_hooks import notify_connector_permissions_changed
from app.services.graph_db.common.app_visibility import CREDENTIALS_REVOKED_AT
from app.services.graph_db.conditions import (
    EQ,
    IS_TRUE,
    NOT_FALSE,
    NOT_NULL,
    NOT_TRUE,
    Cond,
)
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.messaging.interface.producer import IMessagingProducer
from app.services.notification.notification_service import NotificationService
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)
from app.utils.cluster_refresh_lock import (
    HeldLock,
    cluster_refresh_lock,
    refresh_lock_key,
)
from app.utils.credential_refresh_log import (
    EVENT_APP_DISABLED_EVENT_FAILED,
    EVENT_DEAUTHENTICATE_FAILED,
    EVENT_NOT_SCHEDULED,
    EVENT_REVOKED_MARK_FAILED,
    Attempt,
    Kind,
    Trigger,
    fresh_root,
    log_check_failed,
    log_deauthenticated,
    log_refresh_failure,
    log_scheduled,
    log_strike,
    org_of,
    refresh_attempt,
    refresh_scope,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.logging_fields import log_event
from app.utils.oauth_config import (
    apply_tenant_to_microsoft_oauth_url,
    carry_oauth_url_settings,
    get_oauth_config,
    oauth_app_owner,
    pin_oauth_urls,
)
from app.utils.request_context import (
    new_system_root,
    reset_context,
    set_context,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# Consecutive rejections before deactivating; guards against provider blips
MAX_REFRESH_TOKEN_INVALID_FAILURES = 3
# Long enough for the run that turned a connector off to finish and stop asking its owner to reconnect.
SWITCHED_OFF_NOTICE_WINDOW_SECONDS = 15 * 60
# How long the process that turned a connector off has to send its appDisabled event and owner notice before a refresh scan
# takes them over. Far longer than one publish; a scan runs every few minutes, so a notice lost to a crash goes out soon after.
SWITCH_OFF_NOTICE_LEASE_MS = 5 * 60 * 1000

CREDENTIAL_SAVE_ATTEMPTS = 3
CREDENTIAL_SAVE_RETRY_DELAY_SECONDS = 0.5

# Test only: a pause between the provider's answer and the save, to widen the window a delete can race.
_TEST_DELAY_SECONDS = float(os.getenv("TOKEN_REFRESH_TEST_DELAY_SECONDS") or 0)


class CredentialRemovedError(Exception):
    """The credential was removed while it was being refreshed: the new token is not written back."""

    refresh_reason = "credential_removed"


class CredentialSaveError(Exception):
    """A refreshed token could not be stored. With rotating refresh tokens the old
    one is already spent, so the refresh must not be reported as a success."""

    refresh_reason = "save_failed"


class ConnectorGoneError(RefreshConfigError):
    """The connector was deleted or is being deleted: a refreshed token is not stored, so its config stays gone."""

    refresh_reason = "credential_removed"


# Refreshes for one connector must not run concurrently. Providers that rotate
# refresh tokens (GitLab among them) invalidate the old token as soon as the
# first refresh lands, so parallel callers holding the same token are guaranteed
# to be rejected — and those rejections used to be counted as consecutive
# failures and deactivate a perfectly healthy connector.
#
# Keyed by event loop as well as connector: an asyncio.Lock binds to the loop it
# is first awaited on, so a module-level lock reused across loops raises.
_refresh_locks: "weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def connector_refresh_lock(connector_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), connector_id)
    lock = _refresh_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[key] = lock
    return lock


def token_pair(credentials: object) -> tuple[object, object]:
    """The access and refresh token of a stored credential, the identity of what one sign-in or refresh wrote."""
    stored = credentials if isinstance(credentials, dict) else {}
    return stored.get("access_token"), stored.get("refresh_token")


_replaced: ContextVar[str | None] = ContextVar("replaced_access_token", default=None)


@contextmanager
def replacing(access_token: str | None) -> "Iterator[None]":
    """A refresh asked for in this block is to replace ``access_token``, which the provider refused or which runs out: when
    another one is stored by the time the refresh has the lock, it takes that one. A provider that keeps the refresh token
    shows an earlier refresh in nothing else, and Salesforce ends the session before with each: a second refresh would end
    the one just made. Bound, not passed, as subclasses override ``refresh_now`` and what it calls."""
    bound = _replaced.set(access_token)
    try:
        yield
    finally:
        _replaced.reset(bound)


def adopt_stored_token(
    credentials: object, requested_refresh_token: str, replaced: str | None = None,
) -> tuple[Optional[OAuthToken], str]:
    """What a refresh that read ``credentials`` (under the lock) does instead of spending ``requested_refresh_token``:
    ``(token to return without refreshing, or None; the refresh token to spend)``.

    - Nothing stored any more (signed out): ``CredentialRemovedError``, and nothing is refreshed.
    - A stored sign-in with no refresh token (the provider granted none) replaced the one asked for: it is the live
      credential and there is nothing to refresh it with, so it is returned as it is.
    - Another refresh came first, as the stored refresh token is another one, or the stored access token no longer the one to
      be ``replaced``: its access token is returned while still good; else the stored refresh token is the one to spend, never
      the caller's spent one."""
    stored = credentials if isinstance(credentials, dict) else {}
    if not stored.get("access_token") and not stored.get("refresh_token"):
        raise CredentialRemovedError("The credential was removed before its token was refreshed")
    stored_rt = stored.get("refresh_token")
    if not stored_rt:
        return OAuthToken.from_dict(stored), requested_refresh_token
    refreshed = stored_rt != requested_refresh_token or replaced not in (None, stored.get("access_token"))
    if refreshed and stored.get("access_token"):
        live = OAuthToken.from_dict(stored)
        if not live.is_expired:
            return live, stored_rt
    return None, stored_rt


def _switch_off_unfinished(app: dict[str, Any] | None) -> bool:
    """Signed out under the revoked mark, yet still on: a switch-off whose statement landed and whose publish never ran."""
    return bool(app) and app.get(ConnectorStateKeys.IS_AUTHENTICATED) is False and app.get(ConnectorStateKeys.IS_ACTIVE) is True \
        and app.get(CREDENTIALS_REVOKED_AT) is not None


def _switch_off_notice_owed(app: dict[str, Any] | None, now: int) -> bool:
    """Turned off for revoked credentials, signed out and off, with its event and notice owed past the lease: the process that
    turned it off stopped, or its publish failed, before they went out."""
    pending_at = (app or {}).get(ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT)
    return isinstance(pending_at, (int, float)) and not isinstance(pending_at, bool) and now - pending_at >= SWITCH_OFF_NOTICE_LEASE_MS \
        and app.get(CREDENTIALS_REVOKED_AT) is not None and app.get(ConnectorStateKeys.IS_AUTHENTICATED) is not True \
        and app.get(ConnectorStateKeys.IS_ACTIVE) is not True


def connector_refresh_lock_key(connector_id: str) -> str:
    """The lock every process takes on refreshing the connector's stored token (see :func:`cluster_refresh_lock`)."""
    key = refresh_lock_key(f"/services/connectors/{connector_id}/config")
    assert key is not None
    return key



def _once_key(connector_id: str) -> str:
    return f"connector:{connector_id}"


@dataclass(frozen=True)
class _SwitchedOff:
    """A switch-off this process turned off: the owed-notice marker it wrote, and whether its appDisabled event went out."""

    pending_at: int
    event_sent: bool


@dataclass(frozen=True)
class RejectedCredential:
    """The credential the strikes were counted against: the refresh token, or for a connector without one, its access token's
    digest. None of either when it is not known."""

    refresh_token: Optional[str] = None
    access_token_digest: Optional[str] = None


class TokenRefreshService:
    """Service for managing token refresh across all connectors"""

    def __init__(
        self,
        configuration_service: ConfigurationService,
        graph_provider: IGraphDBProvider,
        messaging_producer: Optional[IMessagingProducer] = None,
    ) -> None:
        self.configuration_service = configuration_service
        self.graph_provider = graph_provider
        self._messaging_producer = messaging_producer
        self.logger = logging.getLogger("connector_service.refresh")
        self._refresh_tasks: dict[str, asyncio.Task] = {}
        self._background_tasks: list[asyncio.Task] = []
        self._cancelled_timers: set[asyncio.Task] = set()  # until each has ended: one may still be saving its token
        self._scheduled_at: dict[str, datetime] = {}  # last logged refresh time, so a re-arm of the same one is DEBUG
        self._stops = 0  # bumped by stop(), so a schedule waiting on the graph when it ran arms nothing
        self._running = False
        self._refresh_lock = asyncio.Lock()  # Prevent concurrent refresh operations
        self._processing_connectors: set = set()  # Track connectors currently being processed to prevent recursion
        self._invalid_refresh_failures: dict[str, int] = {}  # Consecutive refresh-token rejections per connector
        # Consecutive runs whose token the source rejected and nothing can refresh, with that token's digest:
        # a new sign-in starts the count again.
        self._rejected_access_tokens: dict[str, tuple[str, int]] = {}
        # When each connector was turned off and its owner told. The run that ran into it sends no
        # reconnect notice of its own, so the owner gets one notice, not two.
        self._told_switched_off: dict[str, float] = {}
        self._switch_off_tasks: set[asyncio.Task] = set()  # held so a running one is not collected
        # A strike's own revoked mark whose take-back failed, by connector, with the time it wrote. Nothing else clears a
        # mark on a connector that stays signed in (a refresh does not), so each scan tries again until the store answers.
        self._marks_to_take_back: dict[str, int] = {}
        # Per-connector lock: Atlassian-style rotating RTs are single-use.
        # refresh_now / delayed / immediate must not POST the same RT twice.
        self._connector_refresh_locks: dict[str, asyncio.Lock] = {}

    def set_messaging_producer(self, producer: IMessagingProducer) -> None:
        """Attach the messaging producer; it starts after this service at app startup."""
        self._messaging_producer = producer

    async def start(self, wait_for_initial_refresh: bool = True) -> None:
        """Start the token refresh service.

        Args:
            wait_for_initial_refresh: When True (default), await the initial
                scan of all authenticated connectors before returning. When
                False, the initial scan is scheduled as a background task so
                the caller (typically app startup) is not blocked on per-
                connector OAuth provider round-trips.
        """
        if self._running:
            return

        self._running = True
        self.logger.info("Starting token refresh service")

        # Start refresh tasks for all active connectors
        first_scan = spawn_detached(self._refresh_all_tokens())
        self._background_tasks.append(first_scan)
        if wait_for_initial_refresh and not await self._first_scan_ended(first_scan):
            return

        # Start periodic refresh check
        self._background_tasks.append(spawn_detached(self._periodic_refresh_check()))

    async def _first_scan_ended(self, scan: asyncio.Task) -> bool:
        """Wait for the scan start() began. False when stop() ran meanwhile, so start() arms no loop after it."""
        try:
            await asyncio.wait({scan})
        except asyncio.CancelledError:
            scan.cancel()
            raise
        if scan not in self._background_tasks:  # stop() forgets every task it cancels
            return False
        self._background_tasks.remove(scan)
        scan.result()
        return True

    async def stop(self) -> None:
        """Stop the token refresh service"""
        self._running = False
        self._stops += 1

        # The first scan and the loops too, not only the per-connector refreshes: `_running` is read
        # only at a loop's next turn, so one asleep or mid-scan would run on after stop() returns.
        tasks = [*self._background_tasks, *self._refresh_tasks.values()]
        self._background_tasks.clear()
        self._refresh_tasks.clear()
        await cancel_and_wait(tasks, self.logger, already_cancelled=tuple(self._cancelled_timers))
        self._scheduled_at.clear()
        self.logger.info("Token refresh service stopped")

    async def _refresh_all_tokens(self) -> None:
        """Refresh tokens for all authenticated connectors (regardless of active status)"""
        # Seed a trace root so every refresh-cycle log line is attributable.
        token = set_context(new_system_root())
        try:
            # Prevent concurrent execution
            async with self._refresh_lock:
                await self._refresh_all_tokens_internal()
        finally:
            reset_context(token)

    async def _is_connector_authenticated(self, connector_id: str) -> bool:
        """
        Check if connector has valid OAuth credentials stored.

        Returns:
            True if connector has refresh_token, False otherwise
        """
        try:
            config_key = f"/services/connectors/{connector_id}/config"
            config = await self.configuration_service.get_config(config_key)

            if not config:
                return False

            credentials = config.get('credentials')
            if not credentials:
                return False

            return bool(credentials.get('refresh_token'))

        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.debug(f"Could not check credentials for connector {connector_id}: {e}")
            return False

    _OAUTH_AUTH_TYPES = ('OAUTH', 'OAUTH_ADMIN_CONSENT')

    def _is_oauth_connector(self, connector: dict[str, any]) -> bool:
        """Check if connector uses OAuth authentication."""
        auth_type = connector.get('authType', '')
        return auth_type in self._OAUTH_AUTH_TYPES

    async def _filter_authenticated_oauth_connectors(
        self,
        connectors: list
    ) -> list:
        """
        Filter connectors to only include authenticated OAuth connectors.

        Args:
            connectors: List of all connectors from database

        Returns:
            List of authenticated OAuth connectors
        """
        authenticated_connectors = []

        for conn in connectors:
            # Only process OAuth connectors
            if not self._is_oauth_connector(conn):
                continue

            # Explicit False only — legacy docs may lack the flag
            if conn.get(ConnectorStateKeys.IS_AUTHENTICATED) is False:
                continue

            if conn.get('status') == APP_STATUS_DELETING:
                continue

            connector_id = conn.get('_key')
            if not connector_id:
                continue

            # Check if connector has credentials. One unreadable config skips that connector, not the whole scan.
            try:
                authenticated = await self._is_connector_authenticated(connector_id)
            except SecretUnavailable as e:
                self.logger.warning(f"Skipping token refresh for connector {connector_id}: its config cannot be read ({e.reason})")
                continue
            if authenticated:
                authenticated_connectors.append(conn)
                self.logger.debug(f"Found authenticated OAuth connector: {connector_id}")

        return authenticated_connectors

    async def _process_connectors_for_refresh(
        self,
        authenticated_connectors: list
    ) -> None:
        """
        Process each authenticated connector for token refresh.
        Deduplicates by connector_id and handles errors gracefully.

        Args:
            authenticated_connectors: List of authenticated OAuth connectors
        """
        processed_connectors = set()

        for connector in authenticated_connectors:
            connector_id = connector.get('_key')

            if not connector_id:
                self.logger.debug("Skipping connector with no ID")
                continue

            if connector_id in processed_connectors:
                self.logger.debug(f"Skipping duplicate connector: {connector_id}")
                continue

            processed_connectors.add(connector_id)
            connector_type = connector.get('type', '')

            # Process this connector (will schedule if not expired, or refresh if expired)
            with self._scope(connector_id, connector_type, trigger=Trigger.SCAN, org_id=org_of(connector)):
                try:
                    await self._refresh_connector_token(connector_id, connector_type)
                except Exception as e:
                    log_check_failed(self.logger, e, once_key=_once_key(connector_id))

    async def _refresh_all_tokens_internal(self) -> None:
        """Internal method to refresh tokens (called with lock held)"""
        try:
            # Org by org: the graph is org-scoped (Postgres refuses an unbound read), and a
            # refresh's deauth writes and the timer it arms act for the connector's org.
            await for_each_org(self.graph_provider, "token_refresh", self._refresh_org_tokens, self.logger)

        except Exception as e:
            self.logger.error(f"Error refreshing tokens: {e}", exc_info=True)

    async def _refresh_org_tokens(self, org_id: str) -> None:
        """Refresh or schedule the tokens of one org's OAuth connectors (called under that org)."""
        # 1. Get the OAuth connectors from database. Only they hold a token; a
        # tenant can have thousands of collection Apps, and loading every App
        # here would stall this service's event loop on each pass. The orgId
        # filter matters where the store ignores the bound org (Arango, Neo4j).
        connectors = []
        for auth_type in self._OAUTH_AUTH_TYPES:
            connectors.extend(await self.graph_provider.get_nodes_by_filters(
                CollectionNames.APPS.value, {"authType": auth_type, "orgId": org_id},
            ))

        # 2. Filter for authenticated OAuth connectors
        authenticated_connectors = await self._filter_authenticated_oauth_connectors(connectors)

        self.logger.debug(f"Found {len(authenticated_connectors)} authenticated OAuth connectors to refresh")

        await self._retry_mark_take_backs(connectors)
        await self._finish_unfinished_switch_offs(connectors)
        await self._deliver_owed_switch_off_notices(connectors)

        # 3. Process each connector for refresh
        await self._process_connectors_for_refresh(authenticated_connectors)

    # ============================================================================
    # Helper Methods for OAuth Config Building
    # ============================================================================

    async def _fetch_shared_oauth_config(
        self,
        oauth_config_id: str,
        connector_type: str
    ) -> dict[str, any]:
        """
        Fetch shared OAuth config from ETCD.

        Returns:
            OAuth config dict if found, empty dict otherwise
        """
        try:
            oauth_config_path = f"/services/oauth/{connector_type.lower().replace(' ', '')}"
            oauth_configs = await self.configuration_service.get_config(oauth_config_path)

            if not oauth_configs or not isinstance(oauth_configs, list):
                self.logger.warning(f"No OAuth configs found for connector type {connector_type}")
                return {}

            # Find the OAuth config by ID
            for oauth_cfg in oauth_configs:
                if oauth_cfg.get("_id") == oauth_config_id:
                    return oauth_cfg

            self.logger.warning("Referenced OAuth config not found in the list for connector type %s", connector_type)
            return {}

        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.warning(
                "Error fetching shared OAuth config for connector type %s: %s",
                connector_type,
                type(e).__name__,
            )
            return {}

    def _enrich_from_registry(
        self,
        oauth_flow_config: dict[str, any],
        connector_type: str
    ) -> None:
        """
        Enrich OAuth config with missing infrastructure fields from registry.
        Modifies oauth_flow_config in-place.
        """
        needs_enrichment = (
            not oauth_flow_config.get(AuthFieldKeys.TOKEN_URL)
            or not oauth_flow_config.get(AuthFieldKeys.AUTHORIZE_URL)
            or OAuthConfigKeys.TOKEN_ACCESS_TYPE not in oauth_flow_config
            or OAuthConfigKeys.ADDITIONAL_PARAMS not in oauth_flow_config
            or OAuthConfigKeys.SCOPE_PARAMETER_NAME not in oauth_flow_config
            or OAuthConfigKeys.TOKEN_RESPONSE_PATH not in oauth_flow_config
        )
        if not needs_enrichment:
            return

        try:
            from app.connectors.core.registry.oauth_config_registry import (
                get_oauth_config_registry,
            )
            oauth_registry = get_oauth_config_registry()
            registry_oauth_config = oauth_registry.get_config(connector_type)

            if not registry_oauth_config:
                return

            if not oauth_flow_config.get(AuthFieldKeys.TOKEN_URL) and registry_oauth_config.token_url:
                oauth_flow_config[AuthFieldKeys.TOKEN_URL] = registry_oauth_config.token_url
            if not oauth_flow_config.get(AuthFieldKeys.AUTHORIZE_URL) and registry_oauth_config.authorize_url:
                oauth_flow_config[AuthFieldKeys.AUTHORIZE_URL] = registry_oauth_config.authorize_url
            if not oauth_flow_config.get(AuthFieldKeys.REDIRECT_URI) and registry_oauth_config.redirect_uri:
                oauth_flow_config[AuthFieldKeys.REDIRECT_URI] = registry_oauth_config.redirect_uri
            if (
                OAuthConfigKeys.TOKEN_ACCESS_TYPE not in oauth_flow_config
                and registry_oauth_config.token_access_type
            ):
                oauth_flow_config[OAuthConfigKeys.TOKEN_ACCESS_TYPE] = (registry_oauth_config.token_access_type)

            if (
                OAuthConfigKeys.ADDITIONAL_PARAMS not in oauth_flow_config
                and registry_oauth_config.additional_params
            ):
                oauth_flow_config[OAuthConfigKeys.ADDITIONAL_PARAMS] = (registry_oauth_config.additional_params)

            if OAuthConfigKeys.SCOPE_PARAMETER_NAME not in oauth_flow_config and registry_oauth_config.scope_parameter_name and registry_oauth_config.scope_parameter_name != "scope":
                oauth_flow_config[OAuthConfigKeys.SCOPE_PARAMETER_NAME] = registry_oauth_config.scope_parameter_name

            if OAuthConfigKeys.TOKEN_RESPONSE_PATH not in oauth_flow_config and registry_oauth_config.token_response_path:
                oauth_flow_config[OAuthConfigKeys.TOKEN_RESPONSE_PATH] = registry_oauth_config.token_response_path

            self.logger.debug(f"Enriched OAuth config from registry for {connector_type}")

        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.debug(f"Could not enrich OAuth config from registry: {e}")

    def _extract_scopes(
        self,
        shared_oauth_config: dict[str, any],
        connector_scope: str
    ) -> list:
        """
        Extract appropriate scopes based on connector scope.

        Args:
            shared_oauth_config: OAuth config with scopes
            connector_scope: Connector scope (personal/team/agent)

        Returns:
            List of scope strings
        """
        scopes_data = shared_oauth_config.get(OAuthConfigKeys.SCOPES, {})

        if not isinstance(scopes_data, dict):
            return scopes_data if isinstance(scopes_data, list) else []

        # Map connector scope to scope key
        scope_key_map = {
            "personal": "personal_sync",
            "team": "team_sync",
            "agent": "agent"
        }
        scope_key = scope_key_map.get(connector_scope.lower(), "team_sync")

        # Get scopes for the specific connector scope
        scope_list = scopes_data.get(scope_key, [])
        return scope_list if isinstance(scope_list, list) else []

    def _extract_credentials_from_oauth_config(
        self,
        shared_oauth_config: dict[str, any]
    ) -> tuple[str, str]:
        """
        Extract clientId and clientSecret from OAuth config.

        Returns:
            Tuple of (client_id, client_secret), both may be None
        """
        oauth_config_data = shared_oauth_config.get(OAuthConfigKeys.CONFIG, {})
        if not oauth_config_data:
            return None, None

        client_id = oauth_config_data.get(AuthFieldKeys.CLIENT_ID) or oauth_config_data.get(AuthFieldKeys.CLIENT_ID_ALT)
        client_secret = oauth_config_data.get(AuthFieldKeys.CLIENT_SECRET) or oauth_config_data.get(AuthFieldKeys.CLIENT_SECRET_ALT)

        return client_id, client_secret

    def _build_oauth_flow_from_shared_config(
        self,
        shared_oauth_config: dict[str, any],
        connector_scope: str,
        connector_type: str
    ) -> dict[str, any]:
        """
        Build OAuth flow config from shared OAuth config.

        Returns:
            OAuth flow config dict with all necessary fields
        """
        # Prefer user-provided URLs from config (e.g. ServiceNow instance URLs); fall back to top-level
        config_data = shared_oauth_config.get(OAuthConfigKeys.CONFIG) or {}
        oauth_flow_config = {
            AuthFieldKeys.AUTHORIZE_URL: config_data.get(AuthFieldKeys.AUTHORIZE_URL)
            or shared_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, ""),
            AuthFieldKeys.TOKEN_URL: config_data.get(AuthFieldKeys.TOKEN_URL)
            or shared_oauth_config.get(AuthFieldKeys.TOKEN_URL, ""),
            AuthFieldKeys.REDIRECT_URI: shared_oauth_config.get(AuthFieldKeys.REDIRECT_URI, ""),
        }

        # Self-managed connectors (GitLab EE, ServiceNow, etc.) keep the host in
        # config.instanceUrl. Propagate it here so get_oauth_config() can
        # redirect SaaS-default OAuth URLs to the user's instance even for
        # legacy connector instances that don't carry instanceUrl in their
        # auth_config.
        if config_data.get(AuthFieldKeys.INSTANCE_URL):
            oauth_flow_config[AuthFieldKeys.INSTANCE_URL] = config_data[AuthFieldKeys.INSTANCE_URL]
        # A Salesforce refresh must go to the login host that issued the token.
        if config_data.get(AuthFieldKeys.LOGIN_URL):
            oauth_flow_config[AuthFieldKeys.LOGIN_URL] = config_data[AuthFieldKeys.LOGIN_URL]
        carry_oauth_url_settings(connector_type, config_data, oauth_flow_config)

        # Add optional infrastructure fields if present
        if OAuthConfigKeys.TOKEN_ACCESS_TYPE in shared_oauth_config:
            oauth_flow_config[OAuthConfigKeys.TOKEN_ACCESS_TYPE] = shared_oauth_config[OAuthConfigKeys.TOKEN_ACCESS_TYPE]
        if OAuthConfigKeys.ADDITIONAL_PARAMS in shared_oauth_config:
            oauth_flow_config[OAuthConfigKeys.ADDITIONAL_PARAMS] = shared_oauth_config[OAuthConfigKeys.ADDITIONAL_PARAMS]

        # Enrich from registry if fields are missing
        self._enrich_from_registry(oauth_flow_config, connector_type)

        # Extract and add scopes
        oauth_flow_config[OAuthConfigKeys.SCOPES] = self._extract_scopes(shared_oauth_config, connector_scope)

        self._apply_directory(oauth_flow_config, config_data)
        return oauth_flow_config

    @staticmethod
    def _apply_directory(oauth_flow_config: dict[str, any], settings: dict[str, any]) -> None:
        """Refresh at the directory the sign-in used: Microsoft refuses an app limited to one at /common."""
        directory = str(settings.get(AuthFieldKeys.TENANT_ID, settings.get("tenant_id")) or "").strip()
        if directory.lower() in ("organizations", "consumers"):  # the sign-in stays at /common for these, too
            return
        for key in (AuthFieldKeys.AUTHORIZE_URL, AuthFieldKeys.TOKEN_URL):
            oauth_flow_config[key] = apply_tenant_to_microsoft_oauth_url(oauth_flow_config.get(key), directory)

    def _build_oauth_flow_from_auth_config(
        self,
        auth_config: dict[str, any],
        base_config: dict[str, any]
    ) -> dict[str, any]:
        """
        Build/enrich OAuth flow config from auth config (fallback).

        Args:
            auth_config: Auth configuration
            base_config: Base OAuth flow config (may be empty or partially filled)

        Returns:
            Enriched OAuth flow config
        """
        # Derive authorize/token URLs from instanceUrl when explicit URLs are absent.
        # This supports self-managed connectors (e.g. GitLab EE) where OAuth endpoints
        # live on the instance host rather than a fixed SaaS domain.
        instance_url = auth_config.get("instanceUrl", "").rstrip("/")

        # Fill in missing fields from auth config
        if not base_config.get(AuthFieldKeys.AUTHORIZE_URL):
            base_config[AuthFieldKeys.AUTHORIZE_URL] = (
                auth_config.get(AuthFieldKeys.AUTHORIZE_URL)
                or (f"{instance_url}/oauth/authorize" if instance_url else "")
            )
        if not base_config.get(AuthFieldKeys.TOKEN_URL):
            base_config[AuthFieldKeys.TOKEN_URL] = (
                auth_config.get(AuthFieldKeys.TOKEN_URL)
                or (f"{instance_url}/oauth/token" if instance_url else "")
            )
        if not base_config.get(AuthFieldKeys.REDIRECT_URI):
            base_config[AuthFieldKeys.REDIRECT_URI] = auth_config.get(AuthFieldKeys.REDIRECT_URI, "")
        if not base_config.get(OAuthConfigKeys.SCOPES):
            base_config[OAuthConfigKeys.SCOPES] = auth_config.get(OAuthConfigKeys.SCOPES, [])
        if not base_config.get(AuthFieldKeys.LOGIN_URL) and auth_config.get(AuthFieldKeys.LOGIN_URL):
            base_config[AuthFieldKeys.LOGIN_URL] = auth_config[AuthFieldKeys.LOGIN_URL]

        self._apply_directory(base_config, auth_config)
        return base_config

    async def _build_complete_oauth_config(
        self,
        connector_id: str,
        connector_type: str,
        auth_config: dict[str, any]
    ) -> dict[str, any]:
        """
        Build complete OAuth flow configuration from all available sources.
        Tries shared OAuth config first, falls back to auth config.

        Args:
            connector_id: Connector ID (for logging)
            connector_type: Connector type
            auth_config: Auth configuration from connector

        Returns:
            Complete OAuth flow config with clientId, clientSecret, and all infrastructure fields

        Raises:
            ValueError: If credentials cannot be found in any source
        """
        oauth_config_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
        connector_scope = auth_config.get(ConnectorRequestKeys.CONNECTOR_SCOPE, "team")
        shared_oauth_config: dict[str, any] = {}

        # Try to use shared OAuth config first
        if oauth_config_id:
            shared_oauth_config = await self._fetch_shared_oauth_config(oauth_config_id, connector_type)

            if shared_oauth_config:
                # Build config from shared OAuth config
                oauth_flow_config = self._build_oauth_flow_from_shared_config(
                    shared_oauth_config,
                    connector_scope,
                    connector_type
                )

                # Extract credentials
                client_id, client_secret = self._extract_credentials_from_oauth_config(shared_oauth_config)

                if client_id and client_secret:
                    oauth_flow_config[AuthFieldKeys.CLIENT_ID] = client_id
                    oauth_flow_config[AuthFieldKeys.CLIENT_SECRET] = client_secret
                    self.logger.debug("Using the shared OAuth config")
                    return self._with_address_rule(oauth_flow_config, connector_scope, shared_oauth_config)

                self.logger.warning("OAuth config found but missing credentials, falling back to auth config")

        # Fallback to auth config
        client_id = auth_config.get(AuthFieldKeys.CLIENT_ID)
        client_secret = auth_config.get(AuthFieldKeys.CLIENT_SECRET)

        if not client_id or not client_secret:
            raise RefreshConfigError(
                f"No OAuth credentials found for connector {connector_id} "
                f"in OAuth config or auth config"
            )

        self.logger.debug("Using the OAuth credentials from the auth config")

        # Build config from auth config
        oauth_flow_config = self._build_oauth_flow_from_auth_config(
            auth_config,
            {}  # Start with empty config
        )
        oauth_flow_config[AuthFieldKeys.CLIENT_ID] = client_id
        oauth_flow_config[AuthFieldKeys.CLIENT_SECRET] = client_secret

        # The URLs and credentials here are the connector's own, not the org app's: it vouches for none of them.
        return self._with_address_rule(oauth_flow_config, connector_scope, {})

    @staticmethod
    def _with_address_rule(
        oauth_flow_config: dict[str, any], connector_scope: str, shared_oauth_config: dict[str, any]
    ) -> dict[str, any]:
        """A person's own connector may carry addresses they typed, so its refresh reaches public
        addresses only, unless it is linked to an org app (one an administrator set up)."""
        linked_to_org_app = bool(shared_oauth_config) and oauth_app_owner(shared_oauth_config) is None
        if str(connector_scope or "").lower() == "personal" and not linked_to_org_app:
            oauth_flow_config["publicOnly"] = True
        return oauth_flow_config

    @staticmethod
    def _scope(
        connector_id: str, connector_type: str, *, trigger: Trigger | None = None, org_id: str | None = None,
    ) -> AbstractContextManager[None]:
        return refresh_scope(
            Kind.CONNECTOR, trigger=trigger, org_id=org_id,
            connector_id=connector_id, connector_type=connector_type or None, provider=connector_type or None,
        )

    def _lock_for_connector(self, connector_id: str) -> asyncio.Lock:
        lock = self._connector_refresh_locks.get(connector_id)
        if lock is None:
            lock = asyncio.Lock()
            self._connector_refresh_locks[connector_id] = lock
        return lock

    def _adopt_already_rotated_token(
        self, config: dict, requested_refresh_token: str
    ) -> tuple[Optional[OAuthToken], str]:
        """If another refresh came first, reuse its live token instead of POSTing again."""
        return adopt_stored_token(config.get("credentials"), requested_refresh_token, _replaced.get())

    # ============================================================================
    # Core Token Refresh Logic
    # ============================================================================

    async def refresh_now(
        self,
        connector_id: str,
        connector_type: str,
        refresh_token: str,
        org_id: str | None = None,
    ) -> OAuthToken:
        """Public entry point for an on-demand OAuth token refresh.

        ``org_id`` Optional
        """
        with self._scope(connector_id, connector_type, trigger=Trigger.ON_DEMAND, org_id=org_id):
            try:
                return await self._perform_token_refresh(
                    connector_id, connector_type, refresh_token
                )
            except RefreshTokenInvalidError as e:
                rejected = e
            # After the except block, so an error the strike handler raises is not chained to the rejection.
            await self._handle_refresh_token_invalid(connector_id, rejected, refresh_token)
            raise rejected

    async def _stored_refresh_token(self, connector_id: str) -> Optional[str]:
        """The refresh token currently persisted for this connector, if any."""
        try:
            config = await self.configuration_service.get_config(
                f"/services/connectors/{connector_id}/config"
            )
            return ((config or {}).get('credentials') or {}).get('refresh_token')
        except SecretUnavailable:
            raise
        except Exception:
            # Unknown beats wrong here: returning None makes the caller count the
            # rejection, which is the existing behaviour.
            return None

    async def _handle_refresh_token_invalid(
        self,
        connector_id: str,
        error: Exception,
        refresh_token: Optional[str] = None,
    ) -> None:
        """Deactivate the connector after MAX_REFRESH_TOKEN_INVALID_FAILURES consecutive rejections."""
        if refresh_token is not None:
            stored = await self._stored_refresh_token(connector_id)
            if stored and stored != refresh_token:
                # The token we were rejected for has already been rotated by a
                # concurrent refresh, so this is a lost race rather than a dead
                # credential. Counting it would deactivate a working connector.
                log_strike(
                    self.logger, strike=self._invalid_refresh_failures.get(connector_id, 0),
                    max_strikes=MAX_REFRESH_TOKEN_INVALID_FAILURES, cause=error, counted=False,
                )
                return

        failures = self._invalid_refresh_failures.get(connector_id, 0) + 1
        self._invalid_refresh_failures[connector_id] = failures
        # The full cause is on the attempt's credential_refresh.end line; the strike carries only its class and OAuth code.
        log_strike(self.logger, strike=failures, max_strikes=MAX_REFRESH_TOKEN_INVALID_FAILURES, cause=error)

        if failures < MAX_REFRESH_TOKEN_INVALID_FAILURES:
            return

        self._invalid_refresh_failures.pop(connector_id, None)
        await self._mark_connector_unauthenticated(
            connector_id, rejected=RejectedCredential(refresh_token=refresh_token) if refresh_token is not None else None,
        )

    async def note_access_token_rejected(self, connector_id: str, access_token: str, cause: Exception) -> bool:
        """A sync's access token was rejected and has no refresh token. True when this rejection, the last of
        MAX_REFRESH_TOKEN_INVALID_FAILURES in a row, switched the connector off and its owner was told."""
        digest = hashlib.sha256(access_token.encode()).hexdigest()
        rejected, count = self._rejected_access_tokens.get(connector_id, (digest, 0))
        strikes = count + 1 if rejected == digest else 1
        log_strike(self.logger, strike=strikes, max_strikes=MAX_REFRESH_TOKEN_INVALID_FAILURES, cause=cause)
        if strikes < MAX_REFRESH_TOKEN_INVALID_FAILURES:
            self._rejected_access_tokens[connector_id] = (digest, strikes)
            return False
        self._rejected_access_tokens.pop(connector_id, None)
        return await self._mark_connector_unauthenticated(
            connector_id, reason="access_token_rejected", rejected=RejectedCredential(access_token_digest=digest),
        )

    def note_access_token_accepted(self, connector_id: str) -> None:
        self._rejected_access_tokens.pop(connector_id, None)
        self._told_switched_off.pop(connector_id, None)

    def told_switched_off_recently(self, connector_id: str) -> bool:
        """Whether this connector was turned off, and its owner told, in the last few minutes."""
        told_at = self._told_switched_off.get(connector_id)
        return told_at is not None and time.monotonic() - told_at < SWITCHED_OFF_NOTICE_WINDOW_SECONDS

    async def _mark_connector_unauthenticated(
        self, connector_id: str, *, reason: str = "refresh_token_invalid", rejected: RejectedCredential | None = None,
    ) -> bool:
        """Flip the connector to unauthenticated so refresh scans stop until re-auth.
        Returns whether its owner was told."""
        # Stopped only once the switch-off is written (a skipped one keeps a signed-in connector's timer), and only this one:
        # a sign-in meanwhile arms a new timer for its credential.
        timer = self._refresh_tasks.get(connector_id)
        in_timer = timer is not None and timer is asyncio.current_task()

        # appDisabled stops a sync of this connector, and this may be running inside that sync; the stop can
        # land while the event is still being published. Cancelling it must not cut off the event, the state
        # write or the owner's notice: nothing tells them once it is off.
        switch_off = spawn_in_request(
            self._switch_off(connector_id, reason=reason, rejected=rejected, timer=timer, in_timer=in_timer), name=f"switch-off-{connector_id}"
        )
        self._switch_off_tasks.add(switch_off)
        switch_off.add_done_callback(self._switch_off_tasks.discard)
        return await asyncio.shield(switch_off)

    async def _switch_off(
        self, connector_id: str, *, reason: str, rejected: RejectedCredential | None = None,
        timer: asyncio.Task | None = None, in_timer: bool = False,
    ) -> bool:
        now = get_epoch_timestamp_in_ms()
        # The revoked mark first: a failed mark leaves the connector signed in, so the next refresh scan strikes again
        # instead of skipping a switched-off connector that its hide-when-off setting never hides.
        try:
            marked = await self._mark_credentials_revoked(connector_id, now)
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_REVOKED_MARK_FAILED, e, level=logging.WARNING)
            return False
        # The credentials live in the config store and the mark in the graph, so no one statement can tie the mark to the
        # rejected credential. A sign-in stores its credentials before it clears the mark: read them after the mark, and a
        # sign-in that lands earlier is seen here, one that lands later clears the mark and so refuses the switch-off below.
        if rejected is not None and not await self._still_stored(connector_id, rejected):
            if marked:
                await self._unmark_credentials_revoked(connector_id, now)
            log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.WARNING, outcome="skipped", reason="signed_in_again")
            return False
        # This strike switches off under the stored mark, whoever wrote it: an earlier strike's take-back still queued
        # would remove the mark of a connector this leaves off.
        self._marks_to_take_back.pop(connector_id, None)
        updated = False
        try:
            # Only while the mark is there (applied above, or set by an earlier strike), in the same statement. Written before
            # anything is told: a refused switch-off must not stop the connector's sync or tell its owner it is off.
            updated = await self.graph_provider.update_node_fields_if(
                connector_id, CollectionNames.APPS.value,
                {ConnectorStateKeys.IS_AUTHENTICATED: False, ConnectorStateKeys.UPDATED_AT_TIMESTAMP: now},
                [Cond(CREDENTIALS_REVOKED_AT, NOT_NULL)],
            )
            if not updated:
                stored = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)
                if stored and stored.get(CREDENTIALS_REVOKED_AT) is None:
                    # The mark was removed since (a sign-in, or a take-back of a strike for the old credential): refusing is
                    # right, and the connector stays on and signed in, so the next scan strikes again if this one is revoked.
                    log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.WARNING, outcome="skipped", reason="mark_removed")
                else:
                    log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.ERROR, outcome="failure", reason="not_updated")
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_DEAUTHENTICATE_FAILED, e, level=logging.ERROR)
        finished = None
        if updated:
            finished = await self._finish_switch_off(connector_id, reason=reason)
            self._stop_timer(connector_id, timer, in_timer=in_timer)
        if marked or updated:
            await notify_connector_permissions_changed(connector_id, await self._org_of_connector(connector_id))
        return finished is not None and await self._tell_switched_off(connector_id, finished)

    async def _finish_switch_off(
        self, connector_id: str, *, reason: str, strikes: int = MAX_REFRESH_TOKEN_INVALID_FAILURES,
    ) -> "_SwitchedOff | None":
        """Turn off a connector whose switch-off statement has landed (signed out under the revoked mark). ``isActive: False`` is
        written first, in one statement and only while the mark is set, the connector is not signed in and it is still on, with
        the owed-notice marker; then appDisabled is published, numbered with the connector's toggle, only to stop its sync. What
        this call turned it off with, or None: exactly one caller turns it off, across scans and processes, and only that one
        tells the owner. A refused write (a sign-in landed, or another caller turned it off first) publishes nothing; a failed
        one leaves the switch-off for the next scan. A process that stops after the write leaves the marker for the scan."""
        pending_at = get_epoch_timestamp_in_ms()
        try:
            # The toggle number is read before the write: a sign-in and an enable that land after it would give a later read
            # the enable's number, and the consumer turns off a connector whose number equals the event's. An enable needs a
            # sign-in first, which makes the write below refuse, so no enable lands between this read and the write.
            # A failed read raises: read as no app, the event would go out numbered 0, which a stored toggle supersedes,
            # and the sync would not stop.
            before = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
            toggle_seq = before.get(ConnectorStateKeys.TOGGLE_SEQ)
            stopped = await self.graph_provider.update_node_fields_if(
                connector_id, CollectionNames.APPS.value,
                {ConnectorStateKeys.IS_ACTIVE: False, ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT: pending_at},
                [
                    Cond(CREDENTIALS_REVOKED_AT, NOT_NULL), Cond(ConnectorStateKeys.IS_AUTHENTICATED, NOT_TRUE),
                    Cond(ConnectorStateKeys.IS_ACTIVE, IS_TRUE),
                ],
            )
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_DEAUTHENTICATE_FAILED, e, level=logging.ERROR)
            return None
        if not stopped:
            stored = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value) or {}
            signed_in_again = stored.get(CREDENTIALS_REVOKED_AT) is None or stored.get(ConnectorStateKeys.IS_AUTHENTICATED) is True
            log_event(
                self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.WARNING, outcome="skipped",
                reason="mark_removed" if signed_in_again else "already_off",
            )
            return None
        return await self._publish_switched_off(connector_id, pending_at, toggle_seq, reason=reason, strikes=strikes)

    async def _publish_switched_off(
        self, connector_id: str, pending_at: int, toggle_seq: int | None, *, reason: str, strikes: int,
    ) -> "_SwitchedOff":
        event_sent = await self._send_app_disabled_event(connector_id, toggle_seq=0 if toggle_seq is None else toggle_seq)
        log_deauthenticated(self.logger, reason=reason, strikes=strikes, app_disabled_event="sent" if event_sent else "not_sent")
        return _SwitchedOff(pending_at=pending_at, event_sent=event_sent)

    async def _tell_switched_off(self, connector_id: str, switched_off: "_SwitchedOff") -> bool:
        """Tell the owner, then remove the owed-notice marker once the event and the notice are both out (or there is no one to
        tell). Kept otherwise, so a scan sends them again after the lease. Whether the owner was told."""
        told = await self._notify_switched_off(connector_id)
        if told:
            self._told_switched_off[connector_id] = time.monotonic()
        if switched_off.event_sent and told is not False:
            await self._clear_switch_off_notice(connector_id, switched_off.pending_at)
        return bool(told)

    async def _clear_switch_off_notice(self, connector_id: str, pending_at: int) -> None:
        """Remove the marker only while it still holds what this caller wrote or claimed: a sign-in removed it, or a scan that
        took over after the lease owns it now. A failed removal sends the notice once more after the lease: at least once."""
        try:
            await self.graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, {}, {ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT: pending_at},
                unset=(ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT,),
            )
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_DEAUTHENTICATE_FAILED, e, level=logging.WARNING)

    async def _deliver_owed_switch_off_notices(self, connectors: list[dict[str, Any]]) -> None:
        """Send the event and notice of each switch-off among one org's connectors whose sender stopped or failed before they
        went out. One scanner takes each over, by moving the marker from the value it read to now while the connector is still
        revoked, signed out and off; a sign-in removes the marker, so it never gets a late notice. The event carries the stored
        toggle: no toggle lands while it is off for a revoked sign-in, since a turn-on is refused until someone signs in."""
        now = get_epoch_timestamp_in_ms()
        for connector in connectors:
            if not _switch_off_notice_owed(connector, now):
                continue
            connector_id = connector.get('_key')
            try:
                stored = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)
                if not _switch_off_notice_owed(stored, now):
                    continue
                claimed = await self.graph_provider.update_node_fields_if(
                    connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT: now},
                    [
                        Cond(ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT, EQ, stored[ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT]),
                        Cond(CREDENTIALS_REVOKED_AT, NOT_NULL), Cond(ConnectorStateKeys.IS_AUTHENTICATED, NOT_TRUE),
                        Cond(ConnectorStateKeys.IS_ACTIVE, NOT_TRUE),
                    ],
                )
            except Exception as e:
                log_refresh_failure(self.logger, EVENT_DEAUTHENTICATE_FAILED, e, level=logging.WARNING)
                continue
            if not claimed:
                continue
            switched_off = await self._publish_switched_off(
                connector_id, now, stored.get(ConnectorStateKeys.TOGGLE_SEQ), reason="owed_switch_off_notice", strikes=0,
            )
            await self._tell_switched_off(connector_id, switched_off)

    async def _finish_unfinished_switch_offs(self, connectors: list[dict[str, Any]]) -> None:
        """Finish each switch-off among one org's connectors whose process stopped after its statement and before its publish: the
        connector is signed out under the revoked mark but still on, so its sync runs on and its owner was never told. Read again
        just before, so one that a sign-in or a finished switch-off changed since the listing is left alone."""
        for connector in connectors:
            if not _switch_off_unfinished(connector):
                continue
            connector_id = connector.get('_key')
            if not _switch_off_unfinished(await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)):
                continue
            switched_off = await self._finish_switch_off(connector_id, reason="unfinished_switch_off", strikes=0)
            if switched_off is not None:
                await self._tell_switched_off(connector_id, switched_off)

    async def _mark_credentials_revoked(self, connector_id: str, now: int) -> bool:
        """Note when the credentials were first found revoked: a hide-when-off connector serves for a day from then.

        Set only while absent, in the store's one statement, so a later strike or a racing writer never restarts the
        day. Returns whether it was written; a store failure raises."""
        return await self.graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, {CREDENTIALS_REVOKED_AT: now}, {CREDENTIALS_REVOKED_AT: None},
        )

    def _stop_timer(self, connector_id: str, timer: asyncio.Task | None, *, in_timer: bool) -> None:
        """Stop the refresh timer the switched-off credential had, unless another has replaced it since. A switch-off running
        inside that timer leaves it to end on its own: cancelling it would abort the caller awaiting this switch-off."""
        if self._refresh_tasks.get(connector_id) is not timer:
            return
        if timer is not None and not in_timer:
            self._cancel_existing_refresh_task(connector_id)
        self._scheduled_at.pop(connector_id, None)

    async def _unmark_credentials_revoked(self, connector_id: str, marked_at: int) -> bool:
        """Take back this strike's own mark, only while it is still the stored one and the connector is signed in. A switch-off
        since (a strike on the new credential, in any process) has adopted the mark, so it stays until a sign-in clears it. A
        failed take-back is kept for the next scan to try again: the sign-in that replaced the credential has already run, and
        nothing else clears it. Returns whether it removed the mark."""
        try:
            return await self.graph_provider.update_node_fields_if(
                connector_id, CollectionNames.APPS.value, {CREDENTIALS_REVOKED_AT: None},
                [Cond(CREDENTIALS_REVOKED_AT, EQ, marked_at), Cond(ConnectorStateKeys.IS_AUTHENTICATED, NOT_FALSE)],
            )
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_REVOKED_MARK_FAILED, e, level=logging.WARNING)
            self._marks_to_take_back[connector_id] = marked_at
            return False

    async def _retry_mark_take_backs(self, connectors: list[dict[str, Any]]) -> None:
        """Try again each failed take-back among one org's connectors. The time it wrote still guards the write, so a mark
        a later strike wrote, or one a sign-in cleared, is left alone, and either ends the retry."""
        for connector in connectors:
            connector_id = connector.get('_key')
            marked_at = self._marks_to_take_back.get(connector_id)
            if marked_at is None:
                continue
            # To its end even when stop() cancels the scan: this memory is the only record that the mark is stale.
            await finish_before_cancel(self._take_back_mark(connector_id, marked_at, org_of(connector)))

    async def _take_back_mark(self, connector_id: str, marked_at: int, org_id: str | None) -> None:
        self._marks_to_take_back.pop(connector_id, None)
        if await self._unmark_credentials_revoked(connector_id, marked_at):
            await notify_connector_permissions_changed(connector_id, org_id)

    async def _still_stored(self, connector_id: str, rejected: RejectedCredential) -> bool:
        """Whether the credential that was rejected is still the stored one. A failed read answers True: the strikes were
        counted against it, and switching off on them is what happened before this check."""
        try:
            config = await self.configuration_service.get_config(
                f"/services/connectors/{connector_id}/config", use_cache=False, raise_on_error=True,
            )
        except Exception:
            return True
        credentials = (config or {}).get('credentials') or {}
        if rejected.refresh_token is not None:
            stored = credentials.get('refresh_token')
            return not stored or stored == rejected.refresh_token
        if rejected.access_token_digest is not None:
            stored = credentials.get('access_token')
            return not stored or hashlib.sha256(stored.encode()).hexdigest() == rejected.access_token_digest
        return True

    async def _org_of_connector(self, connector_id: str) -> str | None:
        """The connector's org, for the permission events; None (they drop every org's caches) when it cannot be read."""
        try:
            return org_of(await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value))
        except Exception:
            return None

    async def _notify_switched_off(self, connector_id: str) -> bool | None:
        """Tell the creator and whoever last synced it; from here on no sync runs to tell them. None: there is no one to tell."""
        producer = self._messaging_producer
        if producer is None:
            return False
        try:
            # A failed read raises, so it answers False (try again) and never None, which removes the owed-notice marker.
            app_doc = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
            org_id = org_of(app_doc)
            recipients = list(dict.fromkeys(
                user for user in (app_doc.get(ConnectorStateKeys.CREATED_BY), app_doc.get("lastSyncedBy")) if user
            ))
            if not org_id or not recipients:
                return None
            connector_type = str(app_doc.get("type") or "")
            name = app_doc.get("name") or connector_type or "Connector"
            service = NotificationService(
                KafkaService(self.configuration_service, self.logger, producer), self.logger
            )
            return await service.publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=f"{name}: sync turned off, sign-in no longer accepted",
                message=(
                    f"{connector_type or 'The source'} kept rejecting this connector's sign-in. It may have been "
                    "revoked or expired, or the OAuth app may have changed. Syncing is off until someone signs in "
                    "again from the connector's settings and turns sync back on."
                ),
                redirect_link=f"workspace/connectors/{app_doc.get('scope')}/?connectorType={connector_type}",
                payload={"connectorId": connector_id},
                recipient_user_ids=recipients,
            )
        except Exception as e:
            self.logger.warning(
                "Could not notify that connector %s was turned off: %s", connector_id, type(e).__name__
            )
            return False

    async def _send_app_disabled_event(self, connector_id: str, *, toggle_seq: int | None = None) -> bool:
        """Publish the platform appDisabled event for this connector instance, numbered with ``toggle_seq`` when given, else
        with the toggle stored now. 0 is a connector never toggled: a toggle since then numbered 1 or more supersedes it."""
        producer = self._messaging_producer
        if producer is None:
            return False

        try:
            app_doc = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)
            if not app_doc:
                return False

            org_id = org_of(app_doc)
            if not org_id:
                edges = await self.graph_provider.get_edges_to_node(
                    f"{CollectionNames.APPS.value}/{connector_id}",
                    CollectionNames.ORG_APP_RELATION.value,
                )
                if edges:
                    from_val = edges[0].get("_from")
                    if from_val: 
                        org_id = from_val.split("/")[-1]


            message = {
                "eventType": "appDisabled",
                "payload": {
                    "orgId": org_id,
                    "appGroup": app_doc.get("appGroup"),
                    "apps": [str(app_doc.get("type", "")).replace(" ", "").lower()],
                    "connectorId": connector_id,
                    "scope": app_doc.get("scope"),
                },
                "timestamp": get_epoch_timestamp_in_ms(),
            }
            seq = app_doc.get(ConnectorStateKeys.TOGGLE_SEQ) if toggle_seq is None else toggle_seq
            if seq is not None:
                # Numbered with the toggle it stops: a consumer that reads a newer toggle turning the connector back on skips it.
                message["payload"][ConnectorStateKeys.TOGGLE_SEQ] = seq
            await producer.send_message(topic="entity-events", message=message)
            self.logger.debug("Sent the appDisabled event")
            return True
        except Exception as e:
            # isActive is already written; without the event, a sync already running is not told to stop here.
            log_refresh_failure(self.logger, EVENT_APP_DISABLED_EVENT_FAILED, e)
            return False

    async def _perform_token_refresh(
        self,
        connector_id: str,
        connector_type: str,
        refresh_token: str
    ) -> OAuthToken:
        """
        Core token refresh logic - performs the actual OAuth token refresh.
        This is the single source of truth for token refresh operations.

        Args:
            connector_id: The connector ID
            connector_type: The connector type
            refresh_token: The refresh token to use

        Returns:
            The new OAuthToken after refresh
        Raises:
            ValueError: If config or credentials are missing
            Exception: If refresh fails
        """
        # Bound here as well as at the entry points, for a caller that comes straight here.
        with self._scope(connector_id, connector_type):
            async with connector_refresh_lock(connector_id), refresh_attempt(
                self.logger, once_key=_once_key(connector_id)
            ) as attempt, cluster_refresh_lock(self.configuration_service, connector_refresh_lock_key(connector_id)) as lock:
                return await self._perform_token_refresh_locked(
                    connector_id, connector_type, refresh_token, attempt, lock
                )

    async def _perform_token_refresh_locked(
        self,
        connector_id: str,
        connector_type: str,
        refresh_token: str,
        attempt: Attempt,
        lock: HeldLock,
    ) -> OAuthToken:
        """Refresh body, serialised per connector by ``_perform_token_refresh``."""
        config_key = f"/services/connectors/{connector_id}/config"
        config = await self.configuration_service.get_config(config_key)
        if not config:
            raise RefreshConfigError(f"No config found for connector {connector_id}")

        adopted, refresh_token = self._adopt_already_rotated_token(config, refresh_token)
        if adopted is not None:
            attempt.reason = "adopted"
            self._invalid_refresh_failures.pop(connector_id, None)
            return adopted

        auth_config = config.get('auth', {})
        oauth_flow_config = await self._build_complete_oauth_config(
            connector_id,
            connector_type,
            auth_config
        )
        carry_oauth_url_settings(connector_type, auth_config, oauth_flow_config)
        pin_oauth_urls(connector_type, oauth_flow_config)
        oauth_config = get_oauth_config(oauth_flow_config)

        from app.connectors.core.base.token_service.oauth_service import OAuthProvider
        oauth_provider = OAuthProvider(
            config=oauth_config,
            configuration_service=self.configuration_service,
            credentials_path=config_key
        )

        try:
            return await finish_before_cancel(
                self._exchange_and_save(
                    connector_id, config_key, oauth_provider, refresh_token, config.get('credentials'), attempt, lock
                ),
                attempt,
            )
        finally:
            await oauth_provider.close()

    async def _exchange_and_save(
        self,
        connector_id: str,
        config_key: str,
        oauth_provider: "OAuthProvider",
        refresh_token: str,
        read_credentials: dict | None,
        attempt: Attempt,
        lock: HeldLock,
    ) -> OAuthToken:
        """Spend the refresh token and save what the provider answered; returns the token now in force."""
        # The only write is the guarded one below: the provider's own would recreate a deleted config.
        new_token = await oauth_provider.refresh_access_token(refresh_token, persist=False)
        if _TEST_DELAY_SECONDS > 0:
            await asyncio.sleep(_TEST_DELAY_SECONDS)
        await lock.ensure_held()
        stored = await self._persist_refreshed_credentials(connector_id, config_key, new_token, read_credentials)
        if stored is not new_token:
            attempt.reason = "superseded"
        self._invalid_refresh_failures.pop(connector_id, None)
        return stored

    async def _connector_writable(self, connector_id: str) -> bool:
        """The connector exists and is not being deleted. A graph that cannot answer raises."""
        app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        return app is not None and app.get('status') != APP_STATUS_DELETING

    async def _persist_refreshed_credentials(
        self,
        connector_id: str,
        config_key: str,
        new_token: OAuthToken,
        read_credentials: dict | None,
    ) -> OAuthToken:
        """Save the new access and refresh token together, retrying a failed write, and return the token now in force.

        Writes only while the stored access and refresh token are still the pair this refresh read (``read_credentials``):
        a sign-in that stored newer credentials meanwhile wins, even one with no refresh token, and its token is returned. A connector removed meanwhile is not written back
        (``CredentialRemovedError``). Never recreates the config: a deleted or DELETING connector raises ``ConnectorGoneError``, and so
        does a delete that ran while the write was in flight, after the written key is removed again. The write is a compare-and-set
        (``update_config``) on the record as stored, so its other fields are never an earlier read's. A stored value that cannot be
        read raises ``SecretUnavailable``. Raises ``CredentialSaveError`` when nothing was stored.
        """
        newer: dict[str, Any] = {}

        async def store(current: Any) -> Any:  # noqa: ANN401
            newer.clear()
            if not isinstance(current, dict):
                raise CredentialRemovedError(f"Connector {connector_id} was removed while its token was being refreshed")
            if not await self._connector_writable(connector_id):
                self.logger.warning("Refresh not saved: connector deleted or being deleted")
                raise ConnectorGoneError(f"Connector {connector_id} was deleted; the refreshed token is not stored")
            stored = current.get('credentials')
            if self._credentials_match(stored, new_token):
                newer["settled"] = True
                return NO_CHANGE  # an earlier write of this refresh holds them
            if token_pair(stored) != token_pair(read_credentials):
                # Written since this refresh read them: a sign-in (with or without a refresh token) or a sign-out.
                if not isinstance(stored, dict) or not stored.get('access_token'):
                    raise CredentialRemovedError(f"Connector {connector_id} was signed out while its token was being refreshed")
                newer["credentials"] = stored
                newer["settled"] = True
                return NO_CHANGE
            return {**current, 'credentials': new_token.to_dict()}

        for attempt in range(1, CREDENTIAL_SAVE_ATTEMPTS + 1):
            try:
                # The connector is checked against the record as stored, in the same compare-and-set as the write.
                wrote = await update_config_changed(self.configuration_service, config_key, store)
            except (CredentialRemovedError, ConnectorGoneError, SecretUnavailable):
                raise
            except Exception as e:
                wrote, error_type = False, type(e).__name__
            else:
                error_type = None
            if not wrote and not newer.get("settled"):
                # Not stored (a store outage or races lost): try again, and fail as a save that never landed.
                self.logger.warning("Saving the refreshed credentials failed",
                                    extra={"attempt": attempt, **({"error_type": error_type} if error_type else {})})
                if attempt < CREDENTIAL_SAVE_ATTEMPTS:
                    await asyncio.sleep(CREDENTIAL_SAVE_RETRY_DELAY_SECONDS * attempt)
                continue
            if "credentials" in newer:
                self.logger.info("Newer credentials were stored while refreshing; keeping them")
                return OAuthToken.from_dict(newer["credentials"])
            # The delete marks the app DELETING before it removes the config, so a delete
            # that slipped between the check and the write is seen here.
            if wrote and not await self._connector_writable(connector_id):
                # The config goes only once the app is gone, so only then did this write recreate it. While
                # DELETING the config is still the connector's: a delete that reverts needs it, and the new
                # token with it, since the old refresh token may be spent.
                if await self.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value, raise_on_error=True,
                ) is None:
                    await delete_config_confirmed(self.configuration_service, config_key)
                self.logger.warning("Refresh not saved: connector deleted while the token was stored")
                raise ConnectorGoneError(f"Connector {connector_id} is deleted or being deleted")
            self.logger.debug("Stored the refreshed credentials")
            return new_token
        raise CredentialSaveError(
            f"Could not save refreshed credentials for connector {connector_id} after "
            f"{CREDENTIAL_SAVE_ATTEMPTS} attempts. The old refresh token may already be spent, "
            f"so the connector may need to be reconnected."
        )

    @staticmethod
    def _credentials_match(stored: dict | None, new_token: OAuthToken) -> bool:
        return (
            isinstance(stored, dict)
            and stored.get('access_token') == new_token.access_token
            and stored.get('refresh_token') == new_token.refresh_token
        )

    def _is_connector_being_processed(self, connector_id: str) -> bool:
        """Check if connector is currently being processed."""
        return connector_id in self._processing_connectors

    def _mark_connector_processing(self, connector_id: str) -> None:
        """Mark connector as being processed."""
        self._processing_connectors.add(connector_id)

    def _unmark_connector_processing(self, connector_id: str) -> None:
        """Remove connector from processing set."""
        self._processing_connectors.discard(connector_id)

    async def _load_token_from_config(self, connector_id: str) -> tuple[OAuthToken, bool]:
        """
        Load OAuth token from connector config.

        Returns:
            Tuple of (token, has_credentials)
            - token: OAuthToken if found, None otherwise
            - has_credentials: True if connector has valid credentials
        """
        config_key = f"/services/connectors/{connector_id}/config"
        config = await self.configuration_service.get_config(config_key)

        if not config:
            return None, False

        credentials = config.get('credentials')
        if not credentials or not credentials.get('refresh_token'):
            return None, False

        token = OAuthToken.from_dict(credentials)
        return token, True

    async def _handle_token_refresh_workflow(
        self,
        connector_id: str,
        connector_type: str,
        token: OAuthToken
    ) -> None:
        """
        Handle the token refresh workflow based on token expiry status.

        Args:
            connector_id: Connector ID
            connector_type: Connector type
            token: Current OAuth token
        """
        # Log token status
        expiry_time = None
        if token.expires_in:
            expiry_time = token.created_at + timedelta(seconds=token.expires_in)

        self.logger.debug(
            f"Token for connector {connector_id}: "
            f"expires_in={token.expires_in}s, "
            f"expiry_time={expiry_time}, "
            f"is_expired={token.is_expired}"
        )

        # If token not expired, just schedule refresh
        if not token.is_expired:
            self.logger.debug(f"Token not expired for connector {connector_id}, scheduling refresh")
            await self.schedule_token_refresh(connector_id, connector_type, token)
            return

        # Token is expired - refresh it now
        self.logger.debug(f"Token expired for connector {connector_id}, refreshing now")
        with replacing(token.access_token):
            new_token = await self._perform_token_refresh(connector_id, connector_type, token.refresh_token)

        # Schedule next refresh for the new token
        await self.schedule_token_refresh(connector_id, connector_type, new_token)

    async def _refresh_connector_token(self, connector_id: str, connector_type: str) -> None:
        """
        Check token status and refresh if needed, then schedule next refresh.
        This method orchestrates the token refresh workflow.

        Args:
            connector_id: Connector ID
            connector_type: Connector type
        """
        # Prevent recursion
        if self._is_connector_being_processed(connector_id):
            self.logger.warning(f"Already processing connector {connector_id}, skipping to prevent recursion")
            return

        self._mark_connector_processing(connector_id)

        # Bound before the try so the RefreshTokenInvalidError handler below can
        # tell which token was rejected even when the load itself raised.
        token = None
        rejected = None

        try:
            try:
                # Load token from config
                token, has_credentials = await self._load_token_from_config(connector_id)

                if not has_credentials:
                    self.logger.debug(f"Connector {connector_id} has no credentials to refresh")
                    return

                # Handle refresh workflow
                await self._handle_token_refresh_workflow(connector_id, connector_type, token)

            except RefreshTokenInvalidError as e:
                rejected = e
            except ConnectorGoneError:
                self._scheduled_at.pop(connector_id, None)
            except Exception as e:
                log_check_failed(self.logger, e, once_key=_once_key(connector_id))
            if rejected is not None:
                # After the except block, so an error the strike handler raises is not chained to the rejection.
                await self._handle_refresh_token_invalid(
                    connector_id, rejected, getattr(token, "refresh_token", None)
                )
        finally:
            # Always remove from processing set
            self._unmark_connector_processing(connector_id)

    async def _periodic_refresh_check(self) -> None:
        """Periodically check and refresh tokens"""
        self.logger.info("Starting periodic token refresh check (every 5 minutes)")
        while self._running:
            try:
                await asyncio.sleep(300)  # Check every 5 minutes
                if self._running:
                    self.logger.debug("Running periodic token refresh check...")
                    await self._refresh_all_tokens()
            except asyncio.CancelledError:
                self.logger.info("Periodic refresh check cancelled")
                break
            except Exception as e:
                self.logger.error(f"Error in periodic refresh check: {e}", exc_info=True)

    async def refresh_connector_token(self, connector_id: str, connector_type: str) -> None:
        """Manually refresh token for a specific connector"""
        await self._refresh_connector_token(connector_id, connector_type)

    def _calculate_refresh_delay(self, token: OAuthToken) -> tuple[float, datetime]:
        """
        Calculate delay until token refresh (10 minutes before expiry).

        Returns:
            Tuple of (delay_seconds, refresh_time)
        """
        refresh_time = token.created_at + timedelta(seconds=max(0, token.expires_in - 600))
        delay = (refresh_time - datetime.now()).total_seconds()
        return delay, refresh_time

    async def _refresh_token_immediately(
        self,
        connector_id: str,
        connector_type: str,
        token: OAuthToken
    ) -> tuple[OAuthToken, bool]:
        """
        Perform immediate token refresh.

        Returns:
            Tuple of (new_token, success)
        """
        try:
            with replacing(token.access_token):
                new_token = await self._perform_token_refresh(connector_id, connector_type, token.refresh_token)
            return new_token, True
        except RefreshTokenInvalidError as e:
            rejected = e
        except ConnectorGoneError:
            return None, False
        except Exception as e:
            log_check_failed(self.logger, e, once_key=_once_key(connector_id))
            return None, False
        # After the except block, so an error the strike handler raises is not chained to the rejection.
        await self._handle_refresh_token_invalid(connector_id, rejected, token.refresh_token)
        return None, False

    def _cancel_existing_refresh_task(self, connector_id: str) -> None:
        """Cancel existing refresh task for connector if one exists."""
        if connector_id not in self._refresh_tasks:
            return

        old_task = self._refresh_tasks[connector_id]

        try:
            current = asyncio.current_task()
        except RuntimeError:  # called with no event loop running
            current = None
        if old_task is current:
            # The timer rescheduling itself must not cancel itself (its next await, a graph read, would be torn down
            # mid-query). It stays tracked, so stop() or another schedule can still cancel it, until its successor replaces it.
            return
        if old_task.done():
            del self._refresh_tasks[connector_id]
            self.logger.debug(f"Removed completed/cancelled task for connector {connector_id}")
        else:
            try:
                old_task.cancel()
                self._cancelled_timers.add(old_task)
                old_task.add_done_callback(self._cancelled_timers.discard)
                self.logger.debug(f"Cancelled existing refresh task for connector {connector_id} to reschedule")
            except Exception as e:
                self.logger.warning(f"Error cancelling existing task for connector {connector_id}: {e}")

    def cancel_connector_refresh(self, connector_id: str) -> None:
        """Stop this process's refresh timer for a connector being deleted."""
        if connector_id in self._refresh_tasks:
            self.logger.info(f"Cancelled existing refresh task for connector {connector_id}")
        self._cancel_existing_refresh_task(connector_id)
        self._scheduled_at.pop(connector_id, None)
        self._invalid_refresh_failures.pop(connector_id, None)

    def _create_refresh_task(
        self,
        connector_id: str,
        connector_type: str,
        delay: float,
        refresh_time: datetime
    ) -> bool:
        """
        Create and store a new refresh task.

        Returns:
            True if task created successfully, False otherwise
        """
        try:
            task = asyncio.create_task(
                self._delayed_refresh(connector_id, connector_type, delay)
            )
            self._refresh_tasks[connector_id] = task
            # The refresh time depends only on the token, so the scan re-arming a live task logs at DEBUG.
            changed = self._scheduled_at.get(connector_id) != refresh_time
            self._scheduled_at[connector_id] = refresh_time
            log_scheduled(self.logger, next_refresh_at=refresh_time, delay_s=delay, changed=changed)
            return True
        except Exception as e:
            self.logger.error(f"Failed to schedule token refresh for connector {connector_id}: {e}", exc_info=True)
            return False

    async def schedule_token_refresh(
        self,
        connector_id: str,
        connector_type: str,
        token: OAuthToken
    ) -> None:
        """
        Schedule token refresh for a specific connector.
        If the token needs immediate refresh (delay <= 0), refreshes it immediately then schedules.

        Args:
            connector_id: Connector ID
            connector_type: Connector type
            token: Current OAuth token
        """
        # The OAuth callback calls this directly, with no refresh scope bound yet.
        with self._scope(connector_id, connector_type):
            await self._schedule_token_refresh(connector_id, connector_type, token)

    async def _schedule_token_refresh(
        self,
        connector_id: str,
        connector_type: str,
        token: OAuthToken
    ) -> None:
        if not self._running:
            self.logger.warning(f"Token refresh service not running, scheduling anyway for {connector_id}")

        if not token.expires_in:
            self.logger.warning(f"Token for connector {connector_id} has no expiry time, cannot schedule refresh")
            return

        self.logger.debug(f"Scheduling token refresh for connector {connector_id} (type: {connector_type})")
        stops = self._stops  # before any await: a stop() during the immediate refresh or the graph read arms nothing

        # Calculate refresh delay
        delay, refresh_time = self._calculate_refresh_delay(token)

        # Handle immediate refresh if needed
        if delay <= 0:
            self.logger.debug(
                f"Token for connector {connector_id} needs immediate refresh "
                f"(expires_in={token.expires_in}s, delay={delay:.1f}s). Refreshing now..."
            )

            new_token, success = await self._refresh_token_immediately(connector_id, connector_type, token)

            if not success:
                return

            # Recalculate delay with new token
            delay, refresh_time = self._calculate_refresh_delay(new_token)

            if delay <= 0:
                # The periodic scan picks it up.
                log_event(self.logger, EVENT_NOT_SCHEDULED, level=logging.WARNING, reason="new_token_due")
                return

            token = new_token
            self.logger.debug("Scheduling the next refresh for the new token")

        # Cancel any existing task
        self._cancel_existing_refresh_task(connector_id)
        before = self._refresh_tasks.get(connector_id)

        try:
            if not await self._connector_writable(connector_id):
                self.logger.debug(f"Connector {connector_id} is deleted or being deleted; no refresh scheduled")
                self._scheduled_at.pop(connector_id, None)
                return
        except Exception as e:
            # The save is guarded too, so a graph that cannot answer here does not stop the timer.
            self.logger.debug(f"Could not read connector {connector_id} before scheduling its refresh: {e}")

        # The graph read awaits: stop() may have run, or another schedule armed a timer. Of two timers the earlier
        # deadline wins (a timer already refreshing is past its deadline, so it is never cancelled mid-rotation).
        if self._stops != stops:
            return
        armed = self._refresh_tasks.get(connector_id)
        if armed is not None and armed is not before and not armed.done():
            if self._scheduled_at.get(connector_id, refresh_time) <= refresh_time:
                return
            armed.cancel()
        # Create new refresh task
        self._create_refresh_task(connector_id, connector_type, delay, refresh_time)

    async def _delayed_refresh(self, connector_id: str, connector_type: str, delay: float) -> None:
        """Delayed token refresh"""
        try:
            await asyncio.sleep(delay)
            with fresh_root(), self._scope(connector_id, connector_type, trigger=Trigger.SCHEDULED):
                self.logger.debug("Scheduled refresh time reached")
                try:
                    await self._refresh_connector_token(connector_id, connector_type)
                except Exception as e:
                    # What _refresh_connector_token lets through (a failing strike handler, the processing-set calls),
                    # caught here so the line keeps the timer's own root and scheduled_by.
                    log_check_failed(self.logger, e, once_key=_once_key(connector_id))
        except asyncio.CancelledError:
            # This is expected when rescheduling - don't log as error
            self.logger.debug(f"Token refresh task cancelled for connector {connector_id} (likely rescheduled)")
            raise
        except Exception as e:
            # fresh_root or the scope failed to enter or exit.
            with self._scope(connector_id, connector_type, trigger=Trigger.SCHEDULED):
                log_check_failed(self.logger, e, once_key=_once_key(connector_id))
        finally:
            # Remove task from tracking only if it's this task
            if connector_id in self._refresh_tasks and self._refresh_tasks[connector_id].done():
                del self._refresh_tasks[connector_id]
