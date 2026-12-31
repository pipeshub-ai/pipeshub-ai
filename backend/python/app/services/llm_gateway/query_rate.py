"""Start-up of the model rate buckets where people are answered: the query service, the harness worker, the model gateway.

These processes only **debit** (queries never wait). Its debits must land in the bucket the indexing service paces
on, so it needs the install secret (the key digest) and the shared store. Both are read here without ever creating the
secret, and a failure never stops the service: debits are skipped and counted until both are bound, and a background task
retries every ``RETRY_S`` seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from app.core.org_context import spawn_detached
from app.services.llm_gateway import rate_bucket
from app.services.llm_gateway.fleet_breaker import (
    install_secret_bound,
    read_install_secret,
)
from app.services.llm_gateway.fleet_redis import (
    bind_fleet_redis,
    fleet_redis_config,
    get_fleet_redis,
    open_fleet_redis,
)
from app.utils.error_class import log_failure

RETRY_S = 30.0
ATTEMPT_TIMEOUT_S = 10.0


def _store_bound() -> bool:
    from app.services.redis.connection_provider_factory import uses_pg_state

    return uses_pg_state() or get_fleet_redis() is not None


def debit_gate() -> str | None:
    """None when query debits may go out, else why they are skipped."""
    if not install_secret_bound():
        return "no_secret"
    if not _store_bound():
        return "no_store"
    return None


class QueryRateBinding:
    def __init__(self, config_service: Any, logger: logging.Logger | Any, *, retry_s: float = RETRY_S) -> None:  # noqa: ANN401
        self._config = config_service
        self._log = logger
        self._retry_s = retry_s
        self._task: asyncio.Task[None] | None = None
        self._registry: Any = None

    @property
    def bound(self) -> bool:
        return debit_gate() is None

    async def attempt(self) -> bool:
        """One try at binding what is missing. Never raises."""
        try:
            if not install_secret_bound() and not await asyncio.wait_for(read_install_secret(self._config), ATTEMPT_TIMEOUT_S):
                self._log.warning("Embedding rate limiter: the install secret is not stored yet; query debits stay off")
                return False
            if not _store_bound():
                fleet, registry = await asyncio.wait_for(
                    self._open_store(), ATTEMPT_TIMEOUT_S
                )
                self._registry = registry
                bind_fleet_redis(fleet)
        except Exception as e:
            rate_bucket.METRICS["embed_rate_query_bind_failed_total"] += 1
            log_failure(self._log, "embed_rate.query_bind_failed", e, level=logging.WARNING, include_error_text=False)
            return False
        return self.bound

    async def _open_store(self) -> tuple[Any, Any]:
        return await open_fleet_redis(self._log, await fleet_redis_config(self._config, raise_on_error=True))

    async def start(self) -> None:
        """Install the gate and bind in the background, retrying until bound. Never raises and never delays start-up."""
        rate_bucket.set_debit_gate(debit_gate)
        self._task = spawn_detached(self._run(), name="embed-rate-query-bind")

    async def _run(self) -> None:
        while True:
            if await self.attempt():
                break
            await asyncio.sleep(self._retry_s)
        self._log.info("Embedding rate limiter bound in the query service")

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        registry, self._registry = self._registry, None
        if registry is not None:
            with contextlib.suppress(Exception):
                await registry.aclose()
