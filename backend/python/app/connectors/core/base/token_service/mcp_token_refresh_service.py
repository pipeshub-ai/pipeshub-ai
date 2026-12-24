"""MCP Token Refresh Service.

Background OAuth token refresh for MCP server instances — separate from the connector and
toolset refresh services (`token_refresh_service.py`, `toolset_token_refresh_service.py`) but
follows the same `start`/`stop`/`_periodic_refresh_check`/`schedule_token_refresh` shape.

Unlike the reference PR, refresh here always uses the `tokenUrl` persisted on the credential
record itself (set at OAuth-code-exchange time) rather than looking it up from a catalog
template — this is what makes refresh work for custom (non-catalog) MCP servers.
"""
import asyncio
import logging
import time
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from app.agents.constants.mcp_server_constants import get_mcp_oauth_states_prefix
from app.agents.mcp import lifecycle as mcp_lifecycle
from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp import token_refresh as mcp_token_refresh
from app.agents.mcp.models import OAuthTokens
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    update_config_changed,
)
from app.core.org_context import spawn_detached
from app.utils.credential_refresh_log import (
    EVENT_DEAUTHENTICATE_FAILED,
    Trigger,
    fresh_root,
    log_check_failed,
    log_deauthenticated,
    log_refresh_failure,
    log_scheduled,
    log_skipped,
    log_strike,
    org_of,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.logging_fields import log_event
from app.utils.request_context import new_system_root, reset_context, set_context
from app.utils.time_conversion import get_epoch_timestamp_in_ms

logger = logging.getLogger("connector_service.refresh")

CREDENTIALS_PREFIX = "/services/mcp/credentials/"
MIN_PATH_PARTS_COUNT = 5  # "", services, mcp, credentials, instanceId, userId
LOCK_TIMEOUT_SECONDS = 30
REFRESH_COOLDOWN_SECONDS = 10
MIN_IMMEDIATE_RECHECK_DELAY_SECONDS = 1
PROACTIVE_REFRESH_WINDOW_SECONDS = 600  # refresh 10 minutes before expiry
MIN_SHORT_LIVED_REFRESH_WINDOW_SECONDS = 60
SHORT_LIVED_TOKEN_BUFFER_RATIO = 0.2
# shortcut: EE imports this name (ee/.../mcp_token_refresh_service.py:23); drop it with the EE port of F22.
MAX_REFRESH_TOKEN_INVALID_FAILURES = mcp_token_refresh.MAX_REFRESH_REJECTIONS
PERIODIC_CHECK_INTERVAL_SECONDS = 300  # 5 minutes
STATE_SWEEP_INTERVAL_SECONDS = 300


def _ids(config_path: str) -> tuple[str, str]:
    """(instance id, owner id) of `/services/mcp/credentials/{instanceId}/{ownerId}`."""
    parts = config_path.strip("/").split("/")
    return parts[-2], parts[-1]


def _once_key(config_path: str) -> str:
    return "mcp:{}/{}".format(*_ids(config_path))  # token_refresh's key: one hourly gate per credential


def _scope(
    config_path: str, *, trigger: Optional[Trigger] = None, org_id: Optional[str] = None,
) -> AbstractContextManager[None]:
    return mcp_token_refresh.credential_scope(*_ids(config_path), trigger=trigger, org_id=org_id)


class MCPTokenRefreshService:
    """Manages background OAuth token refresh across all MCP server instances."""

    def __init__(self, configuration_service: ConfigurationService) -> None:
        self.configuration_service = configuration_service
        self._graph_provider: Any = None  # unused here; a subclass may read it
        self.logger = logger
        self._refresh_tasks: Dict[str, asyncio.Task] = {}
        self._background_tasks: list[asyncio.Task] = []
        self._running = False
        self._refresh_lock = asyncio.Lock()
        self._credential_locks: Dict[str, asyncio.Lock] = {}
        self._schedule_locks: Dict[str, asyncio.Lock] = {}
        self._last_refresh_time: Dict[str, float] = {}
        # shortcut: in-process strikes for the request-shape refusals only (F22), and read by EE's override of
        # _perform_token_refresh / _handle_refresh_token_invalid; remove with the EE port of F22.
        self._invalid_refresh_failures: Dict[str, int] = {}

    def _get_credential_lock(self, config_path: str) -> asyncio.Lock:
        if config_path not in self._credential_locks:
            self._credential_locks[config_path] = asyncio.Lock()
        return self._credential_locks[config_path]

    def set_graph_provider(self, graph_provider: Any) -> None:  # noqa: ANN401
        """Hand over the graph provider the startup service holds. Called before ``start()``; the constructor keeps
        its one-argument form so a subclass that overrides ``__init__(self, configuration_service)`` still works."""
        self._graph_provider = graph_provider

    def _get_schedule_lock(self, config_path: str) -> asyncio.Lock:
        if config_path not in self._schedule_locks:
            self._schedule_locks[config_path] = asyncio.Lock()
        return self._schedule_locks[config_path]

    async def start(self, wait_for_initial_refresh: bool = True) -> None:
        if self._running:
            return
        self._running = True
        self.logger.info("Starting MCP token refresh service")

        if wait_for_initial_refresh:
            await self._refresh_all_tokens()
        else:
            self._background_tasks.append(spawn_detached(self._refresh_all_tokens()))

        self._background_tasks.append(spawn_detached(self._periodic_refresh_check()))
        self._background_tasks.append(spawn_detached(self._periodic_state_sweep()))

    async def stop(self) -> None:
        self._running = False
        # Cancel the initial-scan/periodic loop tasks too, not just per-credential delayed
        # refreshes — without this, an in-flight initial scan (or a periodic loop mid-sleep)
        # keeps running after stop() returns and can schedule new refresh tasks post-shutdown,
        # since `_running = False` alone is only checked at the loops' next iteration.
        for task in self._background_tasks:
            task.cancel()
        self._background_tasks.clear()
        for task in self._refresh_tasks.values():
            task.cancel()
        self._refresh_tasks.clear()
        self.logger.info("MCP token refresh service stopped")

    # ------------------------------------------------------------------
    # Discovery of authenticated OAuth credentials
    # ------------------------------------------------------------------

    async def _refresh_all_tokens(self) -> None:
        token = set_context(new_system_root())
        try:
            async with self._refresh_lock:
                await self._refresh_all_tokens_internal()
        finally:
            reset_context(token)

    async def _refresh_all_tokens_internal(self) -> None:
        try:
            all_keys = await self.configuration_service.list_keys_in_directory(CREDENTIALS_PREFIX)
        except Exception as e:
            self.logger.error(f"Error listing MCP credential keys: {e}", exc_info=True)
            return

        for config_path in all_keys:
            try:
                # /services/mcp/credentials/{instanceId}/{userId} -> exactly 5 parts after strip
                # ("services","mcp","credentials",instanceId,userId). Skips nested sub-keys like
                # .../dcr-client that also live under this prefix.
                path_parts = config_path.strip("/").split("/")
                if len(path_parts) != MIN_PATH_PARTS_COUNT:
                    continue
                # A scheduled refresh re-reads its record when it fires, so the periodic pass
                # only has to find credentials nothing is watching yet.
                if self._has_live_task(config_path):
                    continue
                # A credential whose server is gone (deleted before cleanup existed, or a
                # cleanup that failed) must not be renewed forever.
                if await mcp_lifecycle.credential_has_instance(self.configuration_service, config_path) is False:
                    with _scope(config_path, trigger=Trigger.SCAN):
                        self.logger.info("Removing an MCP credential whose server no longer exists")
                    await self.configuration_service.delete_config(config_path)
                    continue

                with _scope(config_path, trigger=Trigger.SCAN):
                    record, has_oauth, org_id = await self._load_token_from_config(config_path)
                if not has_oauth or record is None:
                    continue

                with _scope(config_path, trigger=Trigger.SCAN, org_id=org_id):
                    try:
                        await self._refresh_credential(config_path)
                    except Exception as e:
                        log_check_failed(self.logger, e, once_key=_once_key(config_path))
            except Exception as e:
                with _scope(config_path, trigger=Trigger.SCAN):
                    log_check_failed(self.logger, e, once_key=_once_key(config_path))

    async def _load_token_from_config(self, config_path: str) -> tuple[Optional[OAuthTokens], bool, Optional[str]]:
        """(tokens, whether they can be refreshed, the record's org). Called inside a refresh scope, which names the trigger."""
        record = await self.configuration_service.get_config(config_path, default=None, use_cache=False)
        if not isinstance(record, dict):
            return None, False, None
        org_id = org_of(record)
        if not record.get("isAuthenticated"):
            return None, False, org_id
        tokens_dict = record.get("oauthTokens")
        if not isinstance(tokens_dict, dict) or not tokens_dict.get("refreshToken"):
            return None, False, org_id
        try:
            token = oauth_client_module.parse_tokens(tokens_dict)
        except oauth_client_module.MCPMalformedTokenError as e:
            # Never refreshed ahead of expiry until someone signs in again: say so, once an hour per credential.
            with _scope(config_path, org_id=org_id):
                log_check_failed(self.logger, e, once_key=_once_key(config_path))
            return None, False, org_id
        return token, True, org_id

    # ------------------------------------------------------------------
    # Refresh execution
    # ------------------------------------------------------------------

    async def _perform_token_refresh(
        self, config_path: str, refresh_token: str, *, stale_access_token: Optional[str] = None,  # noqa: ARG002
    ) -> OAuthTokens:
        """`refresh_token` is accepted for backward-compat call-site parity (see
        `_refresh_credential`) but the actual refresh token used is always the one
        currently persisted on the credential record — resolved, along with the DCR/admin
        OAuth client, by the shared `app.agents.mcp.token_refresh.refresh_credential_record`
        (also used by the `/oauth/refresh` route and, on-demand, the agent-loop runtime).
        """
        instance_id, user_id = _ids(config_path)

        # Every replica schedules every credential; the token it loaded tells the shared
        # refresh whether another replica already rotated it.
        new_tokens = await mcp_token_refresh.refresh_credential_record(
            instance_id, user_id, self.configuration_service, stale_access_token=stale_access_token,
        )

        self._last_refresh_time[config_path] = time.time()
        self._invalid_refresh_failures.pop(config_path, None)
        return new_tokens

    async def _handle_refresh_token_invalid(self, config_path: str, error: Exception) -> None:
        # shortcut: token_refresh's shared rule counts the grant and client refusals; this in-process count is left
        # for the request-shape codes (F22) and for EE, which overrides it. Remove with the EE port of F22.
        if getattr(error, "deauth_reason", None):
            return
        failures = self._invalid_refresh_failures.get(config_path, 0) + 1
        self._invalid_refresh_failures[config_path] = failures
        # The full cause is on the attempt's credential_refresh.end line; the strike carries only its class and OAuth code.
        log_strike(self.logger, strike=failures, max_strikes=MAX_REFRESH_TOKEN_INVALID_FAILURES, cause=error)
        if failures < MAX_REFRESH_TOKEN_INVALID_FAILURES:
            return

        self._invalid_refresh_failures.pop(config_path, None)
        try:
            record = await self.configuration_service.get_config(config_path, default=None, use_cache=False)
            if not isinstance(record, dict):
                log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.ERROR, outcome="failure", reason="not_found")
                return
            now_ms = get_epoch_timestamp_in_ms()

            removed = {"gone": False}

            def sign_out(current: object) -> object:
                # From the stored record, re-read on a lost race: a credential removed meanwhile is not restored.
                if not isinstance(current, dict):
                    removed["gone"] = True
                    return NO_CHANGE
                return {**current, "isAuthenticated": False, "deauthReason": "refresh_token_invalid", "updatedAt": now_ms}

            if await update_config_changed(self.configuration_service, config_path, sign_out):
                log_deauthenticated(self.logger, reason="refresh_token_invalid", strikes=failures)
            elif removed["gone"]:
                # Removed while this ran (Disconnect, Reconnect): nothing to sign out, so not an error.
                log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.INFO, outcome="skipped", reason="credential_removed")
            else:
                log_event(self.logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.ERROR, outcome="failure", reason="not_updated")
        except SecretUnavailable:
            raise
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_DEAUTHENTICATE_FAILED, e, level=logging.ERROR)

    async def _refresh_credential(self, config_path: str) -> None:
        lock = self._get_credential_lock(config_path)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=LOCK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            # Another refresh of this sign-in holds the lock; it releases it when it completes.
            log_skipped(self.logger, reason="lock_wait_timeout")
            return

        try:
            token, has_oauth, _ = await self._load_token_from_config(config_path)
            if not has_oauth or token is None:
                return
            if not token.expires_in:
                # Nothing says when it lapses, so refreshing it on every pass, on every replica,
                # only spends refresh tokens. A 401 from the server refreshes it when needed.
                return

            delay, refresh_time = self._calculate_refresh_delay(token)
            if delay <= 0:
                rejected = None
                try:
                    new_token = await self._perform_token_refresh(
                        config_path, token.refresh_token, stale_access_token=token.access_token,
                    )
                    await self.schedule_token_refresh(config_path, new_token)
                except oauth_client_module.MCPRefreshTokenInvalidError as e:
                    rejected = e
                except Exception as e:
                    log_check_failed(self.logger, e, once_key=_once_key(config_path))
                if rejected is not None:
                    # After the except block, so an error the strike handler raises is not chained to the rejection;
                    # still under the credential lock, so strikes stay serialised.
                    await self._handle_refresh_token_invalid(config_path, rejected)
            else:
                await self.schedule_token_refresh(config_path, token)
        finally:
            lock.release()

    def _calculate_refresh_delay(self, token: OAuthTokens) -> tuple[float, datetime]:
        expires_in = int(token.expires_in or 0)
        now = datetime.now(timezone.utc)
        if expires_in <= 0:
            return 0.0, now

        if expires_in > PROACTIVE_REFRESH_WINDOW_SECONDS:
            refresh_window = PROACTIVE_REFRESH_WINDOW_SECONDS
        else:
            refresh_window = max(MIN_SHORT_LIVED_REFRESH_WINDOW_SECONDS, int(expires_in * SHORT_LIVED_TOKEN_BUFFER_RATIO))
            refresh_window = min(refresh_window, max(1, expires_in - 1))

        created_at = token.created_at if token.created_at.tzinfo else token.created_at.replace(tzinfo=timezone.utc)
        refresh_time = created_at + timedelta(seconds=max(0, expires_in - refresh_window))
        delay = (refresh_time - now).total_seconds()
        return delay, refresh_time

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    async def schedule_token_refresh(self, config_path: str, token: OAuthTokens) -> None:
        if not token.expires_in:
            self.logger.debug(f"MCP token for {config_path} has no expiry; skipping schedule")
            return

        schedule_lock = self._get_schedule_lock(config_path)
        async with schedule_lock:
            existing_task = self._refresh_tasks.get(config_path)
            if existing_task:
                current_task = asyncio.current_task()
                if existing_task is current_task:
                    del self._refresh_tasks[config_path]
                elif not existing_task.done() and not existing_task.cancelled():
                    return
                else:
                    del self._refresh_tasks[config_path]

            delay, refresh_time = self._calculate_refresh_delay(token)
            if delay <= 0:
                # Cooldown only guards this branch — repeatedly computing delay<=0 (e.g. a
                # pathologically short-lived token) would otherwise hammer the refresh
                # endpoint. It must NOT gate the normal case below: `_refresh_credential`
                # calls this right after a successful refresh to schedule the NEXT one from
                # the new token's real expiry, and `_last_refresh_time` was just set to
                # "now" by that same refresh, so an unconditional cooldown check here would
                # always suppress that reschedule and leave recovery to the 5-minute
                # periodic sweep — too slow for short-lived tokens.
                time_since_last = time.time() - self._last_refresh_time.get(config_path, 0)
                if time_since_last < REFRESH_COOLDOWN_SECONDS:
                    return
                delay = MIN_IMMEDIATE_RECHECK_DELAY_SECONDS

            task = asyncio.create_task(self._delayed_refresh(config_path, delay))
            self._refresh_tasks[config_path] = task
            with _scope(config_path):
                # A live timer returned above, so every call that gets here arms a new time.
                log_scheduled(self.logger, next_refresh_at=refresh_time, delay_s=delay, changed=True)

    async def _delayed_refresh(self, config_path: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            with fresh_root(), _scope(config_path, trigger=Trigger.SCHEDULED):
                try:
                    await self._refresh_credential(config_path)
                except Exception as e:
                    # What _refresh_credential lets through (a failing strike handler), on the timer's own root.
                    log_check_failed(self.logger, e, once_key=_once_key(config_path))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # fresh_root or the scope failed to enter or exit.
            with _scope(config_path, trigger=Trigger.SCHEDULED):
                log_check_failed(self.logger, e, once_key=_once_key(config_path))
        finally:
            schedule_lock = self._get_schedule_lock(config_path)
            async with schedule_lock:
                if self._refresh_tasks.get(config_path) is asyncio.current_task():
                    del self._refresh_tasks[config_path]

    def _has_live_task(self, config_path: str) -> bool:
        task = self._refresh_tasks.get(config_path)
        return task is not None and not task.done()

    def cancel_refresh_task(self, config_path: str) -> None:
        task = self._refresh_tasks.get(config_path)
        if not task:
            return
        if not task.done():
            task.cancel()
        del self._refresh_tasks[config_path]

    def cancel_refresh_tasks_for_instance(self, instance_id: str) -> int:
        prefix = f"{CREDENTIALS_PREFIX}{instance_id}/"
        to_cancel = [p for p in self._refresh_tasks if p.startswith(prefix)]
        for path in to_cancel:
            self.cancel_refresh_task(path)
        return len(to_cancel)

    # ------------------------------------------------------------------
    # Periodic passes
    # ------------------------------------------------------------------

    async def _periodic_refresh_check(self) -> None:
        self.logger.info("Starting periodic MCP token refresh check (every 5 minutes)")
        while self._running:
            try:
                await asyncio.sleep(PERIODIC_CHECK_INTERVAL_SECONDS)
                if self._running:
                    await self._refresh_all_tokens()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"Error in periodic MCP refresh check: {e}", exc_info=True)

    async def _periodic_state_sweep(self) -> None:
        """Sweep expired OAuth CSRF states — belt-and-suspenders alongside the opportunistic
        sweep triggered on every `/oauth/authorize` call (catches states nobody ever revisits).
        """
        while self._running:
            try:
                await asyncio.sleep(STATE_SWEEP_INTERVAL_SECONDS)
                if not self._running:
                    break
                now_ms = get_epoch_timestamp_in_ms()
                keys = await self.configuration_service.list_keys_in_directory(get_mcp_oauth_states_prefix())
                for key in keys:
                    state_data = await self.configuration_service.get_config(key, default=None)
                    if isinstance(state_data, dict) and state_data.get("expiresAt", 0) < now_ms:
                        await self.configuration_service.delete_config(key)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.debug(f"MCP OAuth state sweep failed (non-fatal): {e}")
