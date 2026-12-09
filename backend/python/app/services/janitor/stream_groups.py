"""``streamGroups``: removes consumer groups nobody has read for ``JANITOR_STREAM_GROUP_IDLE_SECONDS`` (default 14 days).

A retired group pins the Redis Streams trimmer at its last-delivered id, and on the PostgreSQL queue it gets a delivery row for
every message, so nothing it never reads is ever removed. Only PipesHub's own streams are looked at (``retained_streams`` minus
the edition's external streams, whose groups belong to an outside reader). A group with pending entries is never removed: a
crashed consumer will reclaim them. Neither is a group with entries it has not read yet, or whose backlog Redis cannot tell
(``lag`` missing before Redis 7, or nil): removing it would lose them. Nor a group that has read nothing, whatever id it was
created at (the trimmer already caps its stream).

A service that comes back after its group was removed creates it again: Python consumers from the start of what the stream
still holds, Node consumers from new entries only, unless the consumer reads from the beginning.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.services.messaging.config import MessageBrokerType
    from app.services.messaging.postgres.queue import PgQueue

IDLE_ENV = "JANITOR_STREAM_GROUP_IDLE_SECONDS"
DEFAULT_IDLE_SECONDS = 14 * 24 * 3600.0


def idle_threshold_ms(env: Mapping[str, str] = os.environ) -> int:
    seconds = env_seconds(IDLE_ENV, env)
    return int((DEFAULT_IDLE_SECONDS if seconds is None else seconds) * 1000)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _field(mapping: dict, name: str) -> Any:  # noqa: ANN401 - a raw Redis reply value
    return mapping.get(name, mapping.get(name.encode()))


def _never_read(group: dict) -> bool:
    """Redis 7 reports ``entries-read`` nil until the group's first delivery; a group created at ``$`` has a real last id."""
    for name in ("entries-read", b"entries-read"):
        if name in group:
            return group[name] is None
    return False


def _broker() -> MessageBrokerType:
    from app.services.messaging.config import get_message_broker_type

    return get_message_broker_type()


async def _redis_client(ctx: JanitorContext) -> Any | None:  # noqa: ANN401 - a Redis or RedisCluster client
    from app.services.janitor.redis_access import main_redis

    provider = await main_redis(ctx)
    return provider.get_client() if provider is not None else None


def _own_streams() -> list[str]:
    from app.services.messaging.redis_streams.retention import (
        external_streams,
        retained_streams,
    )

    external = external_streams()
    return [s for s in retained_streams() if s not in external]


def _pg_queue() -> PgQueue:
    from app.services.messaging.postgres.queue import PgQueue

    return PgQueue()


class StreamGroupsTask:
    name = "streamGroups"
    interval_seconds = 6 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        broker: Callable[[], MessageBrokerType] = _broker,
        redis: Callable[[JanitorContext], Awaitable[Any | None]] = _redis_client,
        streams: Callable[[], list[str]] = _own_streams,
        pg_queue: Callable[[], PgQueue] = _pg_queue,
        idle_ms: Callable[[], int] = idle_threshold_ms,
    ) -> None:
        self._broker = broker
        self._redis = redis
        self._streams = streams
        self._pg_queue = pg_queue
        self._idle_ms = idle_ms

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        from app.services.messaging.config import MessageBrokerType

        broker = self._broker()
        if broker == MessageBrokerType.POSTGRES:
            return await self._pg(ctx)
        if broker == MessageBrokerType.REDIS:
            return await self._redis_streams(ctx)
        return BatchResult()

    async def _pg(self, ctx: JanitorContext) -> BatchResult:
        groups = await self._pg_queue().sweep_durable(self._idle_ms() / 1000, dry_run=ctx.dry_run)
        for topic, group in groups:
            self._report(ctx, topic, group, "-")
        return BatchResult(processed=len(groups), deleted=len(groups))

    async def _redis_streams(self, ctx: JanitorContext) -> BatchResult:
        from redis.exceptions import ResponseError

        client = await self._redis(ctx)
        if client is None:
            return BatchResult()
        threshold = self._idle_ms()
        first_seen = ctx.cursor.get("firstSeen") if isinstance(ctx.cursor.get("firstSeen"), dict) else {}
        still_idle: dict[str, int] = {}
        result = BatchResult()
        for stream in self._streams():
            try:
                groups = await client.xinfo_groups(stream)
            except ResponseError as e:
                if "no such key" in str(e).lower():
                    continue
                raise
            for group in groups:
                name = _text(_field(group, "name"))
                last = _text(_field(group, "last-delivered-id") or "0-0")
                consumers = int(_field(group, "consumers") or 0)
                result.processed += 1
                if int(_field(group, "pending") or 0) or (consumers == 0 and last == "0-0") or _never_read(group):
                    continue
                lag = _field(group, "lag")
                if lag is None or int(lag):
                    continue
                if consumers:
                    idle = [int(_field(c, "idle") or 0) for c in await client.xinfo_consumers(stream, name)]
                    if not idle or min(idle) < threshold:
                        continue
                else:
                    # Redis keeps no idle time for a group without consumers: it is counted from when this task first saw it so.
                    key = f"{stream}|{name}"
                    seen = first_seen.get(key)
                    since = int(seen) if isinstance(seen, int) else ctx.now_ms
                    still_idle[key] = since
                    if ctx.now_ms - since < threshold:
                        continue
                    if not ctx.dry_run:
                        still_idle.pop(key)
                if not ctx.dry_run:
                    await client.xgroup_destroy(stream, name)
                self._report(ctx, stream, name, last)
                result.deleted += 1
        result.cursor = {"firstSeen": still_idle}
        return result

    @staticmethod
    def _report(ctx: JanitorContext, stream: str, group: str, last: str) -> None:
        if ctx.dry_run:
            ctx.logger.info("janitor streamGroups dry-run: would destroy %s %s (last delivered %s)", stream, group, last)
        else:
            ctx.logger.warning(
                "janitor streamGroups destroyed consumer group %s on %s (last delivered %s, idle with nothing pending); "
                "a service that returns re-creates it", group, stream, last,
            )
