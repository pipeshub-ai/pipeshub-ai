import asyncio
import json
import time
from logging import Logger
from typing import TYPE_CHECKING, override

from pydantic import JsonValue

from app.core.envelope import sign_message
from app.services.messaging import broker_events
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.interface.producer import (
    SEND_UNCONFIRMED,
    IMessagingProducer,
)
from app.services.redis.config import ClientOptions, RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider
from app.utils.error_class import error_text
from app.utils.loop_bridge import run_on_loop
from app.utils.request_context import inject_envelope
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.redis.connection_provider import (
        IRedisConnectionProvider,
        RedisClient,
    )


class RedisStreamsProducer(IMessagingProducer):
    """Redis Streams implementation of messaging producer"""

    def __init__(
        self, logger: Logger, config: RedisStreamsConfig, provider: "IRedisConnectionProvider | None" = None
    ) -> None:
        self.logger = logger
        self.config = config
        self._provider: "IRedisConnectionProvider" = provider or get_redis_provider(
            RedisConnectionConfig.from_redis_config(config)
        )
        self.redis: "RedisClient | None" = None
        # The loop `self.redis` was connected on. The indexing service sends
        # from its worker loop too, and a connection opened on one loop fails
        # with "attached to a different loop" when another borrows it.
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()

    def _xadd_trim(self, topic: str) -> dict[str, object]:
        """Producer-side trimming applies to a topic with its own cap
        (``topic_max_len``), and otherwise only in legacy ``maxlen`` mode.

        By default nothing is trimmed on write: ``MAXLEN`` ignores consumer
        progress and drops unconsumed events. ``StreamRetention`` trims
        behind the consumer groups instead.
        """
        cap = self.config.topic_max_len.get(topic)
        if cap is not None:
            return {"maxlen": cap, "approximate": True}
        if self.config.retention_mode != "maxlen":
            return {}
        return {"maxlen": self.config.max_len, "approximate": True}

    @override
    async def initialize(self) -> None:
        if self.redis is not None:
            return

        async with self._lock:
            if self.redis is not None:
                return

            try:
                # A caller-owned client, not the shared get_client(): this
                # producer closes its own connection on cleanup(), which
                # would strand every other user of a shared client.
                self.redis = self._provider.create_client(ClientOptions(decode_responses=True))
                await self.redis.ping()
                self._owner_loop = asyncio.get_running_loop()
                if self.config.retention_mode == "maxlen":
                    self.logger.warning(
                        "REDIS_STREAMS_RETENTION_MODE=maxlen: streams are capped at ~%d entries "
                        "and unconsumed events beyond that are dropped",
                        self.config.max_len,
                    )
                self.logger.info(
                    "Redis Streams producer initialized at %s:%s",
                    self.config.host,
                    self.config.port,
                )
            except Exception as e:
                self.redis = None
                self._owner_loop = None
                self.logger.error("Failed to initialize Redis Streams producer: %s", error_text(e))
                raise

    @override
    async def cleanup(self) -> None:
        async with self._lock:
            if self.redis:
                try:
                    await self.redis.aclose()
                    self.redis = None
                    self._owner_loop = None
                    self.logger.info("Redis Streams producer stopped successfully")
                except Exception as e:
                    self.logger.error("Error stopping Redis Streams producer: %s", error_text(e))

    @override
    async def start(self) -> None:
        if self.redis is None:
            await self.initialize()

    @override
    async def stop(self) -> None:
        await self.cleanup()

    @override
    async def send_message(
        self,
        topic: str,
        message: dict[str, JsonValue],
        key: str | None = None,
    ) -> bool:
        # Stamped before the hop: the owner loop's context has no request id.
        return await run_on_loop(
            self._owner_loop, self._send_message(topic, sign_message(topic, inject_envelope(message)), key)
        )

    async def _send_message(
        self,
        topic: str,
        message: dict[str, JsonValue],
        key: str | None,
    ) -> bool:
        started = time.perf_counter()
        try:
            if self.redis is None:
                await self.initialize()

            fields: dict[str, str] = {
                "value": json.dumps(message),
            }
            if key:
                fields["key"] = key

            await self.redis.xadd(  # type: ignore
                topic,
                fields,
                **self._xadd_trim(topic),
            )

            self.logger.debug("Message successfully published to Redis stream %s", topic)
            broker_events.published("redis", topic, message, ok=True, started=started)
            return True

        except Exception as e:
            broker_events.published("redis", topic, message, ok=False, started=started)
            self.logger.error("Failed to send message to Redis stream: %s", error_text(e))
            raise

    @override
    async def send_messages(
        self,
        topic: str,
        messages: list[tuple[str | None, dict[str, JsonValue]]],
    ) -> list[bool]:
        """Pipeline the XADDs instead of awaiting one round trip per message.

        A connector sync flushes batches of 50-100; the base implementation
        sends them one at a time, paying a full Redis round trip each. The
        Kafka producer already overrides this for the same reason.
        """
        if not messages:
            return []
        stamped = [(key, sign_message(topic, inject_envelope(dict(message)))) for key, message in messages]
        try:
            return await run_on_loop(self._owner_loop, self._send_messages(topic, stamped))
        except Exception as e:
            self.logger.error(
                "Failed to publish %d message(s) to Redis stream %s: %s", len(messages), topic, error_text(e)
            )
            return [False] * len(messages)

    async def _send_messages(
        self,
        topic: str,
        messages: list[tuple[str | None, dict[str, JsonValue]]],
    ) -> list[bool]:
        started = time.perf_counter()
        executing = False
        try:
            if self.redis is None:
                await self.initialize()

            pipeline = self.redis.pipeline(transaction=False)  # type: ignore
            for key, message in messages:
                fields: dict[str, str] = {"value": json.dumps(message)}
                if key:
                    fields["key"] = key
                pipeline.xadd(
                    topic,
                    fields,
                    **self._xadd_trim(topic),
                )
            # Per-message results, not one all-or-nothing raise: callers use
            # them to record exactly which records were accepted.
            executing = True
            outcomes = await pipeline.execute(raise_on_error=False)
        except Exception as e:
            # The batch outcome is genuinely unknown here: the connection can
            # drop after Redis has already applied some of the XADDs. Report
            # all of them as unsent anyway (as SEND_UNCONFIRMED, for a caller
            # that must tell the two apart), because the two errors are not
            # symmetric. A record reported unsent that did land is republished
            # by stale-record recovery and de-duplicated downstream by the
            # `record:<id>` lease and the COMPLETED short-circuit -- the
            # pipeline is at-least-once by design. A record reported sent that
            # did *not* land is marked QUEUED with no event behind it and is
            # never indexed. Prefer the recoverable error.
            self.logger.error(
                "Failed to publish %d message(s) to Redis stream %s; treating "
                "the whole batch as unsent: %s",
                len(messages),
                topic,
                error_text(e),
            )
            for _key, message in messages:
                broker_events.published("redis", topic, message, ok=False, started=started)
            return [SEND_UNCONFIRMED if executing else False] * len(messages)

        results = [not isinstance(outcome, Exception) for outcome in outcomes]
        for (_key, message), ok in zip(messages, results, strict=True):
            broker_events.published("redis", topic, message, ok=ok, started=started)
        failed = results.count(False)
        if failed:
            first_error = next(
                (o for o in outcomes if isinstance(o, Exception)), None
            )
            self.logger.error(
                "%d/%d messages failed to publish to %s; first error: %s",
                failed,
                len(messages),
                topic,
                first_error,
            )
        return results

    @override
    async def send_event(
        self,
        topic: str,
        event_type: str,
        payload: dict[str, JsonValue],
        key: str | None = None,
    ) -> bool:
        message: dict[str, JsonValue] = {
            "eventType": event_type,
            "payload": payload,
            "timestamp": get_epoch_timestamp_in_ms(),
        }

        await self.send_message(topic=topic, message=message, key=key)
        self.logger.info(
            "Successfully sent event with type: %s to topic: %s",
            event_type,
            topic,
        )
        return True
