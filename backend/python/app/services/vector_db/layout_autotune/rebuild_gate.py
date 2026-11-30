"""Who may start a layout rebuild now: at most one rebuild per interval across every process and restart.

Each indexing pod runs its own autotuner, and a restart forgets everything in memory, so the interval is a claim
in the configuration store: ``create_config_if_absent`` with the interval as its TTL, which is atomic on Redis,
etcd and PostgreSQL. The claim is a rate limit, not a lock: nobody releases it, it expires.
"""

from __future__ import annotations

import asyncio
import math
import socket
import time
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.config.configuration_service import ConfigurationService

REBUILD_CLAIM_KEY = "/services/vectorStorage/autotune/rebuildClaim"
STORE_TIMEOUT_S = 5.0


class RebuildGate(Protocol):
    async def seconds_since_last_rebuild(self) -> float | None:
        """Seconds since the last claimed rebuild still inside its interval; None when there is none."""

    async def claim(self, interval_s: float) -> bool:
        """Take the right to start one rebuild now; False when another caller took it within the interval."""


class LocalRebuildGate:
    """One process's memory: for tests and for a process without a configuration store."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._claimed_at: float | None = None
        self._interval_s = 0.0

    async def seconds_since_last_rebuild(self) -> float | None:
        if self._claimed_at is None:
            return None
        since = self._clock() - self._claimed_at
        return since if since < self._interval_s else None

    async def claim(self, interval_s: float) -> bool:
        if await self.seconds_since_last_rebuild() is not None:
            return False
        self._claimed_at, self._interval_s = self._clock(), interval_s
        return True


class SharedRebuildGate:
    """The claim in the configuration store, shared by every pod. Store failures raise: no claim, no rebuild."""

    def __init__(
        self,
        config_service: ConfigurationService,
        *,
        clock: Callable[[], float] = time.time,
        host: str | None = None,
        timeout_s: float = STORE_TIMEOUT_S,
    ) -> None:
        self._config = config_service
        self._clock = clock
        self._host = host or socket.gethostname()
        self._timeout_s = timeout_s

    async def seconds_since_last_rebuild(self) -> float | None:
        value = await asyncio.wait_for(
            self._config.get_config(REBUILD_CLAIM_KEY, use_cache=False, raise_on_error=True), self._timeout_s
        )
        claimed_at = value.get("claimedAt") if isinstance(value, dict) else None
        if not isinstance(claimed_at, (int, float)) or isinstance(claimed_at, bool):
            return None
        # Clocks of different pods drift; a claim "from the future" still counts as just made.
        return max(0.0, self._clock() - claimed_at)

    async def claim(self, interval_s: float) -> bool:
        value = {"claimedAt": self._clock(), "host": self._host, "intervalS": interval_s}
        return await asyncio.wait_for(
            self._config.create_config_if_absent(REBUILD_CLAIM_KEY, value, ttl_seconds=math.ceil(interval_s)),
            self._timeout_s,
        )
