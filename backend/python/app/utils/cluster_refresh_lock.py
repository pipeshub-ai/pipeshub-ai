"""A lock on refreshing one stored OAuth credential, held across every process of the install.

Providers that rotate refresh tokens invalidate the old one on first use. Two processes that read the same refresh token
(several workers or pods of one service, or two services) would both spend it, and the loser stores a token the provider
already revoked: the sign-in is lost. An ``asyncio.Lock`` only orders one process, so the lock is a key in the shared config
store, created only if absent and with a TTL so a crashed holder cannot keep it.

The TTL bounds the lock, so every holder's work must end well inside it: a token request times out after
``TOKEN_REQUEST_TIMEOUT_SECONDS`` (``oauth_service``, ``agents/mcp/oauth_client``), a third of the TTL. Before storing what
it got, a holder checks it still holds the lock (:meth:`HeldLock.held`) and stores nothing if it does not.

Whoever waited for the lock must re-read the stored credential before calling the provider: the holder may have rotated it.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.config.configuration_service import ConfigurationService

# Three times the longest token request (TOKEN_REQUEST_TIMEOUT_SECONDS), so a live holder keeps the lock; short enough that
# a crashed holder blocks refreshes only briefly.
CLUSTER_LOCK_TTL_SECONDS = 60
CLUSTER_LOCK_WAIT_SECONDS = 20.0
CLUSTER_LOCK_POLL_SECONDS = 0.25
# The total time one token request may take, everywhere a refresh holds this lock.
TOKEN_REQUEST_TIMEOUT_SECONDS = 20.0


class RefreshLockTimeoutError(Exception):
    """Another process held the credential's refresh lock for the whole wait: the refresh is busy, the sign-in is not
    known to be bad. Worth trying again shortly."""

    refresh_reason = "lock_contention"


class RefreshLockLostError(Exception):
    """The lock expired before the refresh stored its token, so another process may be refreshing the same credential:
    nothing was stored."""

    refresh_reason = "lock_lost"


def refresh_lock_key(credentials_path: str) -> str | None:
    """The lock on refreshing the credential stored at ``credentials_path``, for the paths that hold refreshable OAuth
    tokens (a connector's config, a toolset sign-in); None for any other path. Outside the prefixes their readers list."""
    match credentials_path.strip("/").split("/"):
        case ["services", "connectors", connector_id, "config"]:
            return f"/services/connectors/{connector_id}/refresh-lock"
        case ["services", "toolsets", instance_id, owner_id]:
            return f"/services/oauths/toolsets/refresh-locks/{instance_id}/{owner_id}"
    return None


class HeldLock:
    def __init__(self, config_service: ConfigurationService, key: str, token: str) -> None:
        self._config, self._key, self._token = config_service, key, token

    async def held(self) -> bool:
        """Whether this lock is still ours: false once it expired, whether or not another holder took it since."""
        current = await self._config.get_config(self._key, default=None, use_cache=False)
        return isinstance(current, dict) and current.get("owner") == self._token

    async def ensure_held(self) -> None:
        """Raises :class:`RefreshLockLostError` when the lock is no longer ours."""
        if not await self.held():
            raise RefreshLockLostError("The refresh lock expired before the new token was stored; nothing was stored")


@asynccontextmanager
async def cluster_refresh_lock(
    config_service: ConfigurationService,
    key: str,
    *,
    ttl_seconds: float | None = None,
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
    busy: Callable[[], Exception] | None = None,
) -> AsyncIterator[HeldLock]:
    """Hold ``key`` in the config store for the block. Raises ``busy()`` (default :class:`RefreshLockTimeoutError`) when
    another holder keeps it for ``wait_seconds``. A store failure raises: it is not a free lock. Unset times are this
    module's constants, read at the call."""
    ttl_seconds = CLUSTER_LOCK_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    wait_seconds = CLUSTER_LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
    poll_seconds = CLUSTER_LOCK_POLL_SECONDS if poll_seconds is None else poll_seconds
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_seconds
    while not await config_service.create_config_if_absent(key, {"owner": token}, ttl_seconds=ttl_seconds):
        if time.monotonic() >= deadline:
            raise busy() if busy is not None else RefreshLockTimeoutError(
                "Another process is still refreshing this credential"
            )
        await asyncio.sleep(poll_seconds)
    lock = HeldLock(config_service, key, token)
    try:
        yield lock
    finally:
        # Best effort, so a store outage here does not replace the block's own outcome: the TTL frees the key anyway.
        with contextlib.suppress(Exception):
            # Only our own lock: after an expiry another holder may own the key now.
            # shortcut: read then delete, so a holder that outlived the TTL by the width of this gap can drop a successor's
            # lock; the store has no compare-and-delete in Python. Every holder's work ends well inside the TTL (see the
            # module docstring), so this needs a holder stalled for more than the TTL minus one token request.
            if await lock.held():
                await config_service.delete_config(key)
