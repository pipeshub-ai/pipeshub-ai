"""The deployment's main Redis for janitor tasks, or None when there is no shared Redis server."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.janitor.task import JanitorContext
    from app.services.redis.connection_provider import IRedisConnectionProvider

# Modes with no Redis server every process shares: state is in PostgreSQL or in each process.
_NO_SHARED_REDIS = ("postgres", "inprocess")


async def main_redis(ctx: JanitorContext) -> IRedisConnectionProvider | None:
    from app.services.redis.config import RedisConnectionConfig
    from app.services.redis.connection_provider_factory import (
        default_redis_mode,
        get_redis_provider,
    )

    if default_redis_mode() in _NO_SHARED_REDIS:
        return None
    conf = await ctx.app_container.config_service().get_redis_config()
    return get_redis_provider(RedisConnectionConfig.from_redis_config(conf))
