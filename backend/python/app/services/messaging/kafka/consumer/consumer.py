import asyncio
import json
import time
from collections import deque
import logging
from logging import Logger
from typing import TYPE_CHECKING, Any, Optional

from aiokafka import AIOKafkaConsumer  # type: ignore
from pydantic import ValidationError

from app.core.envelope import DuplicateEnvelope, EnvelopeRejected, Inbox, decode_message, open_configured, record_processed
from app.core.org_context import spawn_detached
from app.exceptions.non_retryable import NonRetryableError
from app.services.messaging import dead_letters, message_log
from app.services.messaging.config import MessageHandler, StreamMessage, messaging_env
from app.services.messaging.error_classifier import MessageErrorClassifier, MessageErrorType
from app.services.messaging.interface.consumer import IMessagingConsumer
from app.utils.error_class import log_failure
from app.services.messaging.kafka.config.kafka_config import KafkaConsumerConfig, kafka_security_kwargs
from app.services.messaging.kafka.consumer.broker_time import broker_time, warn_if_producer_time
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiokafka.structs import TopicPartition

    from app.services.messaging.retry_manager import RetryManager

MAX_CONCURRENT_TASKS = 5  # Maximum number of messages to process concurrently
# How many recently settled offsets are remembered per partition for redelivery dedup.
SETTLED_OFFSET_WINDOW = 4096


class _SettledOffsets:
    """The last ``limit`` offsets settled on one partition: O(1) lookup, bounded size."""

    __slots__ = ("_order", "_seen")

    def __init__(self, limit: int) -> None:
        self._order: deque[int] = deque(maxlen=limit)
        self._seen: set[int] = set()

    def add(self, offset: int) -> None:
        if offset in self._seen:
            return
        if len(self._order) == self._order.maxlen:
            # An offset older than the window would be evicted next anyway; adding it
            # would evict one a replay is about to redeliver, and so on down the span.
            if offset < self._order[0]:
                return
            self._seen.discard(self._order[0])  # the append below evicts it
        self._order.append(offset)
        self._seen.add(offset)

    def __contains__(self, offset: int) -> bool:
        return offset in self._seen

    def __len__(self) -> int:
        return len(self._seen)


class KafkaMessagingConsumer(IMessagingConsumer):
    """Kafka implementation of messaging consumer.

    Uses Redis-based RetryManager for persistent retry tracking across restarts.
    Messages are processed sequentially. A message that fails with a transient
    error is not committed: its partition is seeked back to it and paused for
    one poll interval, then it and the messages after it are read again, until
    it succeeds or reaches max_delivery_attempts and is skipped. Other
    partitions keep flowing meanwhile.
    """

    def __init__(
        self,
        logger: Logger,
        kafka_config: KafkaConsumerConfig,
        retry_manager: Optional["RetryManager"] = None,
        inbox: Inbox | None = None,
    ) -> None:
        self.logger = logger
        self.inbox = inbox  # skips events this group already finished (see app.services.messaging.inbox)
        self.consumer: AIOKafkaConsumer | None = None
        self.running = False
        self.kafka_config = kafka_config
        # Recently settled offsets per "topic-partition", so a redelivery of one
        # (a rebalance, a seek, a commit that failed) is skipped. Bounded per
        # partition and O(1) to look up; see _SettledOffsets.
        self.processed_messages: dict[str, _SettledOffsets] = {}
        self.consume_task = None
        self.message_handler = None
        self.retry_manager = retry_manager
        # Only partitions this class paused for a retry, so resuming them
        # never un-pauses one that something else paused.
        self._retry_paused: dict["TopicPartition", float] = {}
        # Counted in memory as well as in Redis, so a Redis outage cannot
        # retry a failing message forever.
        self._failed_attempts: dict[str, int] = {}
        # Returns False while this consumer is full. Unlike Redis Streams, we
        # cannot simply stop polling: getmany() must keep being called or the
        # group coordinator evicts the member on max_poll_interval_ms. So we
        # pause the assigned partitions instead and keep polling.
        self.capacity_gate: "Callable[[], bool] | None" = None
        # Only what backpressure paused, so clearing it never cuts a retry hold short.
        self._backpressure_paused: set["TopicPartition"] = set()
        self._backpressure_logged = False

    @staticmethod
    def kafka_config_to_dict(kafka_config: KafkaConsumerConfig) -> dict[str, Any]:
        """Convert KafkaConsumerConfig dataclass to dictionary format for aiokafka consumer"""
        config: dict[str, Any] = {
            'bootstrap_servers': ",".join(kafka_config.bootstrap_servers),
            'group_id': kafka_config.group_id,
            'auto_offset_reset': kafka_config.auto_offset_reset,
            'enable_auto_commit': kafka_config.enable_auto_commit,
            'client_id': kafka_config.client_id,
            'topics': kafka_config.topics  # Include topics in the dictionary
        }

        config.update(kafka_security_kwargs(ssl_enabled=kafka_config.ssl, sasl=kafka_config.sasl))
        return config

    # implementing abstract methods from IMessagingConsumer
    async def initialize(self) -> None:
        """Initialize the Kafka consumer"""
        if not self.kafka_config:
            raise ValueError("Kafka configuration is not valid")

        # Convert KafkaConsumerConfig to dictionary format for aiokafka
        kafka_dict = KafkaMessagingConsumer.kafka_config_to_dict(self.kafka_config)
        topics = kafka_dict.pop('topics')

        # Initialize consumer with aiokafka
        self.consumer = AIOKafkaConsumer(
            *topics,
            **kafka_dict
        )

        await self.consumer.start() # type: ignore
        self.logger.info("Successfully initialized aiokafka consumer")

    # implementing abstract methods from IMessagingConsumer
    async def cleanup(self) -> None:
        """Stop the Kafka consumer and clean up resources"""
        try:
            if self.consumer:
                await self.consumer.stop()
                self.logger.info("Kafka consumer stopped")
        except Exception as e:
            self.logger.error(f"Error during cleanup: {error_text(e)}")

    # implementing abstract methods from IMessagingConsumer
    async def start(
        self,
        message_handler: MessageHandler,
    ) -> None:
        """Start consuming messages with the provided handler"""
        self.running = True
        self.message_handler = message_handler

        # initialize consumer
        if not self.consumer:
            await self.initialize()

        # create a task for consuming messages
        self.consume_task = spawn_detached(self.__consume_loop())
        self.logger.info("Started Kafka consumer task")

    # implementing abstract methods from IMessagingConsumer
    async def stop(self, message_handler: MessageHandler | None = None) -> None:
        """Stop consuming messages"""
        self.running = False

        if self.consume_task:
            self.consume_task.cancel()
            try:
                await self.consume_task
            except asyncio.CancelledError:
                pass

        if self.consumer:
            await self.consumer.stop()
            self.logger.info("Kafka consumer stopped")

    # implementing abstract methods from IMessagingConsumer
    def is_running(self) -> bool:
        """Check if consumer is running"""
        return self.running

    async def __process_message(self, message) -> tuple[bool, Optional[Exception]]:
        """Process incoming Kafka messages using the provided handler.

        Returns:
            Tuple of (success, exception) where exception is set on failure
            for classification by the caller.
        """
        try:
            message_id = f"{message.topic}-{message.partition}-{message.offset}"
            if self.__is_message_processed(message_id):
                message_log.note(outcome="skipped", reason="already_settled")
                return True, None

            # Message decoding and parsing
            message_value = message.value
            size_bytes = len(message_value) if isinstance(message_value, (bytes, str)) else None
            parsed_message = None

            try:
                if isinstance(message_value, bytes):
                    message_value = message_value.decode("utf-8")

                if isinstance(message_value, str):
                    try:
                        parsed_message = decode_message(message_value)
                    except json.JSONDecodeError as e:
                        message_log.note(reason="unparseable", size_bytes=size_bytes)
                        return False, e
                else:
                    message_log.note(reason="unparseable")
                    return False, ValueError(f"Unexpected message type: {type(message_value)}")

            except UnicodeDecodeError as e:
                message_log.note(reason="unparseable", size_bytes=size_bytes)
                return False, e

            if not self.message_handler:
                message_log.note(reason="no_handler", size_bytes=size_bytes)
                return False, ValueError("No message handler available")
            if not isinstance(parsed_message, dict):
                message_log.note(reason="unparseable", size_bytes=size_bytes)
                return False, NonRetryableError("message is not an envelope")

            # Carry the producer's trace id into consumer-side logs.
            message_log.bind_envelope(parsed_message)
            try:
                opened = await open_configured(
                    message.topic, parsed_message, inbox=self.inbox, consumer=self.kafka_config.group_id,
                    accepted_at=broker_time(message),
                )
            except DuplicateEnvelope:
                message_log.note(outcome="skipped", reason="duplicate")
                return True, None
            except EnvelopeRejected as e:
                message_log.note(reason="envelope_rejected", code=e.reason, **e.facts())
                warn_if_producer_time(self.logger, message, e)
                return False, e
            message_log.bind_opened(opened.ctx, opened.message)
            try:
                stream_message = StreamMessage(**opened.message)
            except ValidationError as e:
                message_log.note(reason="unparseable", exc=e)
                return False, e
            result = await self.message_handler(stream_message)
            if not result:
                message_log.note(reason="handler_false")
            else:
                await record_processed(self.inbox, self.kafka_config.group_id, opened.ctx)
            return result, None

        except Exception as e:
            message_log.note(reason="exception", exc=e)
            return False, e

    def _apply_backpressure(self) -> None:
        """Pause or resume assigned partitions from the capacity gate.

        Ported from IndexingKafkaConsumer rather than shared: this class's
        semaphore and task-wrapper are dead code, so there was nothing to reuse.

        Asymmetry worth knowing: a paused partition head-of-line-blocks every
        other connector whose events landed on it, where Redis Streams merely
        defers the message to another consumer.
        """
        if self.capacity_gate is None or self.consumer is None:
            return

        if not self.capacity_gate():
            assigned = self.consumer.assignment()
            not_paused = assigned - self.consumer.paused()
            if not_paused:
                self.consumer.pause(*not_paused)
                self._backpressure_paused |= not_paused
            if not self._backpressure_logged:
                self.logger.warning("Sync backpressure engaged: pausing partition reads")
                self._backpressure_logged = True
        else:
            # A partition held for a retry stays paused until its own timer
            # resumes it; one revoked meanwhile cannot be resumed at all.
            ours = (self._backpressure_paused & self.consumer.assignment()) - set(self._retry_paused)
            self._backpressure_paused.clear()
            if ours:
                self.consumer.resume(*ours)
            if self._backpressure_logged:
                self.logger.info("Sync backpressure cleared: resuming partition reads")
                self._backpressure_logged = False

    async def __consume_loop(self) -> None:
        """Main consumption loop with Redis-based retry tracking."""
        try:
            self.logger.info("Starting Kafka consumer loop")
            failures = message_log.LoopFailures(self.logger)
            while self.running:
                try:
                    self.__resume_retried_partitions()
                    self._apply_backpressure()

                    # Get messages asynchronously with timeout
                    message_batch = await self.consumer.getmany(
                        timeout_ms=messaging_env.message_timeout_ms,
                        max_records=messaging_env.message_batch_size_simple,
                    )  # type: ignore

                    if not message_batch:
                        await asyncio.sleep(0.1)
                        continue

                    for topic_partition, messages in message_batch.items():
                        for message in messages:
                            message_id = f"{message.topic}-{message.partition}-{message.offset}"
                            with message_log.delivery(
                                self.logger, topic=message.topic, message_id=message_id,
                                broker="kafka", published_at_ms=getattr(message, "timestamp", None),
                            ):
                                if not await self.__handle_message(topic_partition, message, message_id):
                                    break

                except asyncio.CancelledError:
                    self.logger.info("Kafka consumer task cancelled")
                    break
                except Exception as e:
                    failures.failed(e, retry_in_s=1)
                    await asyncio.sleep(1)

        except Exception as e:
            log_failure(self.logger, "consumer.loop_stopped", e, level=logging.ERROR)
        finally:
            await self.cleanup()

    async def __handle_message(self, topic_partition: "TopicPartition", message: Any, message_id: str) -> bool:  # noqa: ANN401 - aiokafka ConsumerRecord
        """Handle one delivery and settle or retry it. False when the partition was rewound for a
        retry: the rest of the batch is read again and must not be handled now.

        A message given up on writes its dead-letter line before the commit: the retried attempts were WARNINGs,
        so a cancellation during the commit must not leave a dropped message without its ERROR."""
        try:
            if await self.__attempts_exhausted(message_id):
                # Given up on earlier, but that commit failed.
                message_log.note(reason="attempts_exhausted")
                return await self.__drop(topic_partition, message, message_id, attempts=messaging_env.max_delivery_attempts)

            success, exc = await self.__process_message(message)

            if success:
                await self.__commit_settled(topic_partition, message, message_id)
                message_log.end("ack")
                return True
            # Classify exception to determine commit behavior
            error_type = MessageErrorType.TRANSIENT
            if exc:
                error_type = MessageErrorClassifier.classify_by_exception(exc)

            if error_type == MessageErrorType.TERMINAL or not self.retry_manager:
                # Terminal, or no retry manager (always commit to avoid an infinite loop): dropped.
                return await self.__drop(topic_partition, message, message_id, attempts=None)
            count, should_dead_letter = await self.__count_failed_attempt(message_id)
            if should_dead_letter:
                return await self.__drop(topic_partition, message, message_id, attempts=count, attempt=count)
        except Exception as e:
            message_log.note(reason="exception", exc=e)
            count, give_up = await self.__count_failed_attempt(message_id)
            if give_up:
                return await self.__drop(topic_partition, message, message_id, attempts=count, attempt=count)

        # Kafka never re-sends a fetched record on its own, so
        # without this seek the rest of the batch is skipped and
        # the next commit moves past it for good.
        self.__retry_later(topic_partition, message.offset)
        message_log.end("retry", attempt=count)
        return False

    async def __drop(self, topic_partition: "TopicPartition", message: Any, message_id: str, *, attempts: int | None, **facts: object) -> bool:  # noqa: ANN401 - aiokafka ConsumerRecord
        """Give a message up: ``attempts`` were used up, or None when no retry could help (``facts``: for its log line). It is kept first; if that
        fails it is not committed, and is read again (False, as for any retry)."""
        try:
            await dead_letters.keep_value(
                message.topic, self.kafka_config.group_id, message_id, message.value,
                reason=message_log.why("terminal" if attempts is None else "attempts_exhausted"), attempts=attempts or 1,
            )
        except Exception as e:
            self.__retry_later(topic_partition, message.offset)
            message_log.end("retry", reason="keep_failed", exc=e)
            return False
        message_log.end("dead_letter", **facts)
        await self.__commit_settled(topic_partition, message, message_id)
        return True

    async def __commit_settled(self, topic_partition: "TopicPartition", message: Any, message_id: str) -> None:  # noqa: ANN401 - aiokafka ConsumerRecord
        """Commit a message that is done, terminal or given up on.

        Its retry count is cleared only once the commit succeeds: a message
        given up on keeps its exhausted count, so if it is redelivered it is
        committed without running the handler again.
        """
        # Mark as processed only once settled (prevents skipped retries)
        self.__mark_message_processed(message_id)
        try:
            await self.consumer.commit({topic_partition: message.offset + 1})  # type: ignore
        except Exception as e:
            # This message is settled, so a later commit on the partition
            # that covers it is still correct.
            self.logger.error(f"Failed to commit {message_id}: {error_text(e)}")
            return
        self.logger.debug(
            f"Committed offset for {message.topic}-{message.partition} at offset {message.offset}"
        )
        await self.__clear_retry_tracking(message_id)

    def __retry_later(self, topic_partition: "TopicPartition", offset: int) -> None:
        """Rewind the partition to ``offset`` and hold it for one poll interval,
        so a brief outage does not use up max_delivery_attempts within
        milliseconds, while other partitions keep being read."""
        try:
            self.consumer.seek(topic_partition, offset)  # type: ignore
        except Exception as e:
            # Typically the partition was revoked mid-batch; its new owner
            # starts from the committed offset, which is still this message.
            self.logger.error(f"Failed to seek {topic_partition} back to {offset}: {error_text(e)}")
            return
        try:
            self.consumer.pause(topic_partition)  # type: ignore
        except Exception as e:
            self.logger.error(f"Failed to pause {topic_partition} for a retry: {error_text(e)}")
            return
        self._retry_paused[topic_partition] = time.monotonic() + messaging_env.message_timeout_ms / 1000

    def __resume_retried_partitions(self) -> None:
        now = time.monotonic()
        for topic_partition, resume_at in list(self._retry_paused.items()):
            if resume_at > now:
                continue
            del self._retry_paused[topic_partition]
            try:
                self.consumer.resume(topic_partition)  # type: ignore
            except Exception as e:
                # Revoked while paused; whoever owns it now reads it from the committed offset.
                self.logger.warning(f"Could not resume {topic_partition} after a retry pause: {error_text(e)}")

    def __count_attempt_in_memory(self, message_id: str) -> int:
        self._failed_attempts[message_id] = self._failed_attempts.get(message_id, 0) + 1
        return self._failed_attempts[message_id]

    async def __attempts_exhausted(self, message_id: str) -> bool:
        """Whether earlier deliveries used up the attempts; notes this delivery's number."""
        max_attempts = messaging_env.max_delivery_attempts
        failures = self._failed_attempts.get(message_id, 0)
        if failures < max_attempts and self.retry_manager is not None:
            try:
                failures = max(failures, await self.retry_manager.get_count(message_id))
            except Exception as e:
                self.logger.error(f"Failed to read retry count for {message_id}: {error_text(e)}")
        message_log.note(attempt=failures + 1)
        return failures >= max_attempts

    async def __count_failed_attempt(self, message_id: str) -> tuple[int, bool]:
        """Count one failed attempt; returns ``(attempts, give_up)``."""
        max_attempts = messaging_env.max_delivery_attempts
        in_memory = self.__count_attempt_in_memory(message_id)
        if self.retry_manager is None:
            return in_memory, in_memory >= max_attempts
        try:
            count, give_up = await self.retry_manager.increment_and_check(message_id, max_attempts)  # type: ignore
        except Exception as e:
            self.logger.error(f"Failed to record retry count for {message_id}: {error_text(e)}")
            count, give_up = in_memory, False
        return max(count, in_memory), give_up or in_memory >= max_attempts

    async def __clear_retry_tracking(self, message_id: str) -> None:
        self._failed_attempts.pop(message_id, None)
        if self.retry_manager is None:
            return
        try:
            await self.retry_manager.clear(message_id)
        except Exception as e:
            # Harmless: the key expires on its TTL, and offsets are never reused.
            self.logger.error(f"Failed to clear retry count for {message_id}: {error_text(e)}")

    def __is_message_processed(self, message_id: str) -> bool:
        """Check if a message has already been processed."""
        topic_partition = "-".join(message_id.split("-")[:-1])
        offset = int(message_id.split("-")[-1])
        return (
            topic_partition in self.processed_messages
            and offset in self.processed_messages[topic_partition]
        )

    def __mark_message_processed(self, message_id: str) -> None:
        """Mark a message as processed."""
        topic_partition = "-".join(message_id.split("-")[:-1])
        offset = int(message_id.split("-")[-1])
        if topic_partition not in self.processed_messages:
            self.processed_messages[topic_partition] = _SettledOffsets(SETTLED_OFFSET_WINDOW)
        self.processed_messages[topic_partition].add(offset)
