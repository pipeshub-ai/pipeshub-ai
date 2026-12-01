"""A lock on refreshing one stored OAuth credential, held across every process of the install.

Providers that rotate refresh tokens invalidate the old one on first use. Two processes that read the same refresh token
(several workers or pods of one service, or two services) would both spend it, and the loser stores a token the provider
already revoked: the sign-in is lost. An ``asyncio.Lock`` only orders one process, so the lock is a key in the shared config
store, created only if absent and with a TTL so a crashed holder cannot keep it.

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

# Longer than one refresh can take (a token request times out well before), so a live holder keeps the lock; short enough
# that a crashed holder blocks refreshes only briefly.
CLUSTER_LOCK_TTL_SECONDS = 60
CLUSTER_LOCK_WAIT_SECONDS = 20.0
CLUSTER_LOCK_POLL_SECONDS = 0.25


class RefreshLockTimeoutError(Exception):
    """Another process held the credential's refresh lock for the whole wait: the refresh is busy, the sign-in is not
    known to be bad."""

    refresh_reason = "lock_contention"


@asynccontextmanager
async def cluster_refresh_lock(
    config_service: ConfigurationService,
    key: str,
    *,
    ttl_seconds: int = CLUSTER_LOCK_TTL_SECONDS,
    wait_seconds: float = CLUSTER_LOCK_WAIT_SECONDS,
    poll_seconds: float = CLUSTER_LOCK_POLL_SECONDS,
    busy: Callable[[], Exception] | None = None,
) -> AsyncIterator[None]:
    """Hold ``key`` in the config store for the block. Raises ``busy()`` (default :class:`RefreshLockTimeoutError`) when
    another holder keeps it for ``wait_seconds``. A store failure raises: it is not a free lock."""
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_seconds
    while not await config_service.create_config_if_absent(key, {"owner": token}, ttl_seconds=ttl_seconds):
        if time.monotonic() >= deadline:
            raise busy() if busy is not None else RefreshLockTimeoutError(
                "Another process is still refreshing this credential"
            )
        await asyncio.sleep(poll_seconds)
    try:
        yield
    finally:
        # Best effort, so a store outage here does not replace the block's own outcome: the TTL frees the key anyway.
        with contextlib.suppress(Exception):
            # Only our own lock: after an expiry another holder may own the key now.
            # shortcut: read then delete, so a holder that outlived the TTL by the width of this gap can drop a successor's
            # lock; the store has no compare-and-delete in Python. Add one to KeyValueStore if refreshes ever near the TTL.
            current = await config_service.get_config(key, default=None, use_cache=False)
            if isinstance(current, dict) and current.get("owner") == token:
                await config_service.delete_config(key)
