"""One lease per janitor task, so two replicas never work the same task at once."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)

if TYPE_CHECKING:
    from logging import Logger

    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.messaging.config import RedisConfig

# Above a slow batch, below the gap a dead leader leaves; refreshed between batches.
LEASE_TTL_SECONDS = 600


def lease_key(task: str) -> str:
    return f"janitor:{task}:leader"


class NullLock:
    """For tasks that run on every host (``leased = False``): always held."""

    async def try_acquire(self) -> bool:
        return True

    async def refresh(self) -> bool:
        return True

    async def release(self) -> None:
        return None

    async def close(self) -> None:
        return None


def janitor_lock(logger: Logger, redis_config: RedisConfig, task: str, owner: str) -> LeaderLock:
    """Redis SET NX, or the PostgreSQL lock row when Redis is replaced by PostgreSQL."""
    return VectorMembershipBackfillLeaderLock(
        logger, redis_config, owner, ttl_seconds=LEASE_TTL_SECONDS, key=lease_key(task),
    )
