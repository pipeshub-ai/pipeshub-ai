import dataclasses
import os
from logging import Logger
from typing import TYPE_CHECKING

from app.services.distributed.interface import (
    IDistributedLeaseManager,
    IRetryTracker,
)
from app.services.messaging.cleanup_lane import (
    CleanupLaneProducer,
    cleanup_lane_enabled,
)
from app.services.messaging.config import (
    ConsumerType,
    MessageBrokerType,
    RedisConfig,
    RedisStreamsConfig,
    Topic,
    get_message_broker_type,
    messaging_env,
)
from app.services.messaging.fail_safe_retry_tracker import FailSafeRetryTracker
from app.services.messaging.inbox import shared_inbox
from app.services.messaging.interface.admin import IMessageAdmin
from app.services.messaging.interface.consumer import IMessagingConsumer
from app.services.messaging.interface.producer import IMessagingProducer
from app.services.messaging.kafka.config.kafka_config import (
    KafkaConsumerConfig,
    KafkaProducerConfig,
)
from app.services.messaging.lanes.assignment import (
    AssignedRedisLaneRouter,
    shared_lane_assignments,
)
from app.services.messaging.lanes.hash_router import RedisLaneRouter, build_lane_router
from app.services.messaging.lanes.interface import LaneAssignmentMode, LaneConfig
from app.services.messaging.lanes.producer import LaneAwareProducer
from app.services.messaging.postgres.admin import PgMessageAdmin
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.producer import PgMessagingProducer
from app.services.messaging.redis_streams.admin import RedisStreamsAdmin
from app.services.messaging.redis_streams.broadcast_consumer import (
    RedisStreamsBroadcastConsumer,
)
from app.services.messaging.redis_streams.consumer import RedisStreamsConsumer
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.redis_streams.producer import RedisStreamsProducer
from app.services.messaging.retry_manager import RetryManager
from app.services.messaging.scheduling.interface import (
    FairnessKeyExtractor,
    FairSchedulerConfig,
    IndexingFairness,
    WeightProvider,
)
from app.services.messaging.scheduling.key_extractors import CompositeKeyExtractor
from app.services.pg_state import PgLeaseManager, PgRetryTracker
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.connection_provider_factory import (
    get_redis_provider,
    uses_pg_state,
)

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Mapping

    from app.services.messaging.backpressure import BackpressureCoordinator
    from app.services.messaging.connector_off import ConnectorOffFilter
    from app.services.messaging.consumer_concurrency import PriorityLane, StageAdmission
    from app.services.messaging.disposition import AbandonedMessageSink
    from app.services.messaging.lanes.interface import LaneRouter
    from app.services.messaging.precision_check import PrecisionHandBack
    from app.services.messaging.worker_loop import WorkerLoop
    from app.services.resource_governor import ResourceGovernor


def _fair_scheduler_config_from_env() -> FairSchedulerConfig:
    """OSS default fair-scheduling config.

    Lives here rather than on ``MessagingEnvConfig`` so the generic messaging
    config module stays independent of the scheduling package; this factory is
    already the one place that knows how consumers are composed.
    """
    return FairSchedulerConfig(
        enabled=messaging_env.fair_scheduling_enabled,
        key_fields=messaging_env.fair_scheduling_key_fields,
        default_quantum=messaging_env.fair_scheduling_quantum,
        max_buffered_messages=messaging_env.fair_scheduling_max_buffer,
        max_per_entity_messages=messaging_env.fair_scheduling_max_per_entity,
        max_dwell_seconds=messaging_env.fair_scheduling_max_dwell_seconds,
        parallel_partitions=messaging_env.fair_scheduling_parallel_partitions,
        max_remembered_positions=messaging_env.fair_scheduling_max_remembered_positions,
        org_share_floor=messaging_env.fair_scheduling_org_share_floor,
    )


def lane_config_from_env() -> LaneConfig:
    """OSS default lane config. ``lane_count`` of 1 disables laning."""
    return LaneConfig(
        lane_count=messaging_env.fair_scheduling_lane_count,
        lane_key_field=messaging_env.fair_scheduling_lane_key_field,
        laned_topics=messaging_env.fair_scheduling_laned_topics,
        assignment=LaneAssignmentMode(messaging_env.fair_scheduling_lane_assignment),
        assignment_cache_seconds=messaging_env.fair_scheduling_lane_cache_seconds,
    )


def _build_producer_lane_router(
    logger: Logger,
    lane_config: LaneConfig,
    broker_type: MessageBrokerType,
    config: KafkaProducerConfig | RedisStreamsConfig,
) -> "LaneRouter":
    """The hash router, or on Redis with assignment on, the lane map's router.

    The lane map lives on the broker's own Redis, so a lookup and the publish
    it serves fail together. Only ``record-events`` is assigned, since that is
    the topic the creation and delete hooks and the indexing consumer keep the
    map for; any other laned topic keeps hashing, and with ``record-events``
    not laned there is nothing to assign.
    """
    topic = Topic.RECORD_EVENTS.value
    if (
        broker_type != MessageBrokerType.REDIS
        or lane_config.assignment is not LaneAssignmentMode.ASSIGNED
        or topic not in lane_config.laned_topics
    ):
        return build_lane_router(lane_config, broker_type == MessageBrokerType.KAFKA)
    assignments = shared_lane_assignments(
        logger,
        get_redis_provider(RedisConnectionConfig.from_redis_config(config)),
        topic=topic,
        fallback_lane_count=lane_config.lane_count,
        cache_seconds=lane_config.assignment_cache_seconds,
    )
    return AssignedRedisLaneRouter(assignments, logger)


def lane_topics_for(
    topic: str,
    broker_type: MessageBrokerType | None = None,
    only_lanes: frozenset[int] | None = None,
) -> list[str]:
    """Every topic a consumer must subscribe to to receive all of ``topic``,
    or with ``only_lanes``, the base stream and those lanes (Redis Streams).

    With laning off this is just ``[topic]``, so callers can use it
    unconditionally.
    """
    lane_config = lane_config_from_env()
    if not lane_config.enabled or topic not in lane_config.laned_topics:
        if only_lanes is not None:
            raise ValueError(f"{topic} is not laned, so a lane subset cannot be read")
        return [topic]
    if broker_type is None:
        broker_type = get_message_broker_type()
    if only_lanes is None:
        router = build_lane_router(lane_config, broker_type == MessageBrokerType.KAFKA)
        return router.lane_topics(topic)
    if broker_type != MessageBrokerType.REDIS:
        raise ValueError("A lane subset can only be read on Redis Streams")
    outside = sorted(lane for lane in only_lanes if lane >= lane_config.lane_count)
    if outside:
        raise ValueError(
            f"Lanes {outside} are outside the {lane_config.lane_count} configured lanes"
        )
    router = RedisLaneRouter(lane_config.lane_count)
    # The base stream only holds what was written before laning; every
    # replica keeps draining it.
    return [topic] + [router.lane_name(topic, lane) for lane in sorted(only_lanes)]


def _reject_namespaced_redis_streams() -> None:
    """Refuse `REDIS_KEY_NAMESPACE` + `MESSAGE_BROKER=redis`.

    The namespace isolates KV keys, caches, retry counters, leases and the
    BullMQ queue, but NOT Redis Streams: stream names round-trip through
    `xreadgroup` into `xack`, and the indexing consumer derives lane numbers
    from them, so prefixing them is a change with real message-loss risk that
    has to land on its own.

    Until it does, two releases pointed at one endpoint would share every
    stream *and* consumer group -- so a message produced by release A can be
    delivered to release B's consumer and acked there, and A never sees it.
    Setting the namespace is an explicit request for isolation, so failing
    fast is the honest answer; silently not isolating routes work to the
    wrong deployment.
    """
    namespace = os.getenv("REDIS_KEY_NAMESPACE", "").strip()
    if namespace:
        raise ValueError(
            f"REDIS_KEY_NAMESPACE={namespace!r} does not isolate Redis Streams, "
            "so two deployments sharing this endpoint would consume each "
            "other's messages. Use a separate Redis/Valkey instance per "
            "deployment for MESSAGE_BROKER=redis, or switch to "
            "MESSAGE_BROKER=kafka."
        )


class MessagingFactory:
    """Factory for creating messaging service instances.

    For consumers that implement failure-based retry tracking (KafkaMessagingConsumer,
    RedisStreamsConsumer when configured with a RetryManager), a RetryManager can be
    provided for persistent retry tracking across restarts. If not provided, consumers
    may operate with different or no retry tracking depending on their implementation.
    """

    @staticmethod
    def create_retry_manager(
        logger: Logger,
        redis_config: RedisConfig,
        ttl_seconds: int = RetryManager.DEFAULT_TTL_SECONDS,
    ) -> IRetryTracker:
        """Create a RetryManager for persistent failure retry tracking.

        This RetryManager stores retry counts in Redis and can be used by both Kafka
        and Redis Streams consumers that implement failure-based retry logic. It is
        wrapped so that the retry budget still holds while Redis does not answer.

        Args:
            logger: Logger instance
            redis_config: Redis configuration for retry tracking storage
            ttl_seconds: TTL for retry keys (default: 24 hours)

        Returns:
            The tracker (must call initialize() before use)
        """
        if uses_pg_state():      # counters shared by every worker process, in PostgreSQL
            return PgRetryTracker(ttl_seconds=ttl_seconds)
        return FailSafeRetryTracker(
            RetryManager(
                logger=logger,
                redis_config=redis_config,
                ttl_seconds=ttl_seconds,
            ),
            logger,
            ttl_seconds=ttl_seconds,
        )

    @staticmethod
    def create_lease_manager(logger: Logger, redis_config: RedisConfig) -> IDistributedLeaseManager:
        """Cluster-wide capacity leases: Redis ZSETs, or rows in PostgreSQL when ``REDIS_MODE=postgres``."""
        if uses_pg_state():
            return PgLeaseManager()
        from app.services.messaging.distributed_concurrency import (
            DistributedConcurrencyManager,
        )

        return DistributedConcurrencyManager(
            logger,
            redis_config,
            key_prefix=messaging_env.concurrency_key_prefix,
            operation_timeout_seconds=messaging_env.concurrency_redis_timeout_seconds,
            max_connections=messaging_env.concurrency_redis_max_connections,
        )

    @staticmethod
    def create_producer(
        logger: Logger,
        config: KafkaProducerConfig | RedisStreamsConfig | None = None,
        broker_type: MessageBrokerType | None = None,
        lane_config: LaneConfig | None = None,
    ) -> IMessagingProducer:
        """Create a messaging producer based on broker type.

        Args:
            lane_config: Optional lane routing config; defaults to the
                env-driven one. Laning is off unless ``lane_count > 1``.
        """
        if broker_type is None:
            broker_type = get_message_broker_type()

        producer: IMessagingProducer
        if broker_type == MessageBrokerType.REDIS:
            _reject_namespaced_redis_streams()
        if broker_type == MessageBrokerType.POSTGRES:
            producer = PgMessagingProducer(logger, config if isinstance(config, RedisStreamsConfig) else None)
        elif broker_type == MessageBrokerType.KAFKA:
            if config is None:
                raise ValueError("Kafka producer config is required")
            if not isinstance(config, KafkaProducerConfig):
                raise TypeError(
                    f"Expected KafkaProducerConfig, got {type(config).__name__}"
                )
            from app.services.messaging.kafka.producer.producer import (
                KafkaMessagingProducer,  # aiokafka: only when Kafka is the broker
            )

            producer = KafkaMessagingProducer(logger, config)
        else:
            if config is None:
                raise ValueError("Redis Streams config is required")
            if not isinstance(config, RedisStreamsConfig):
                raise TypeError(
                    f"Expected RedisStreamsConfig, got {type(config).__name__}"
                )
            producer = RedisStreamsProducer(logger, config)

        # Innermost, so a lane decorator's stream name is recognised as well (see cleanup_lane).
        if cleanup_lane_enabled():
            producer = CleanupLaneProducer(producer)

        # Wrapping here is what routes all twelve existing publish sites
        # without editing any of them -- including the two that publish with
        # no key at all. With laning off the producer is returned unwrapped,
        # so the publish path stays exactly what it is today.
        lane_config = lane_config or lane_config_from_env()
        if not lane_config.enabled:
            return producer
        return LaneAwareProducer(
            logger,
            producer,
            _build_producer_lane_router(logger, lane_config, broker_type, config),
            lane_config,
        )

    @staticmethod
    def create_admin(
        logger: Logger,
        config: KafkaProducerConfig | RedisStreamsConfig,
        broker_type: MessageBrokerType | None = None,
    ) -> IMessageAdmin:
        """Topic administration for the configured broker (creates missing topics)."""
        if broker_type is None:
            broker_type = get_message_broker_type()
        if broker_type == MessageBrokerType.POSTGRES:
            return PgMessageAdmin(logger)
        if broker_type == MessageBrokerType.KAFKA:
            if not isinstance(config, KafkaProducerConfig):
                raise TypeError(f"Expected KafkaProducerConfig, got {type(config).__name__}")
            from app.services.messaging.kafka.admin import KafkaAdmin

            return KafkaAdmin(logger, config)
        if not isinstance(config, RedisStreamsConfig):
            raise TypeError(f"Expected RedisStreamsConfig, got {type(config).__name__}")
        return RedisStreamsAdmin(logger, config)

    @staticmethod
    def create_consumer(
        logger: Logger,
        config: KafkaConsumerConfig | RedisStreamsConfig | None = None,
        broker_type: MessageBrokerType | None = None,
        consumer_type: ConsumerType = ConsumerType.SIMPLE,
        retry_manager: IRetryTracker | None = None,
        producer: IMessagingProducer | None = None,
        concurrency_manager: IDistributedLeaseManager | None = None,
        governor: "ResourceGovernor | None" = None,
        backpressure_coordinator: "BackpressureCoordinator | None" = None,
        fair_scheduler_config: FairSchedulerConfig | None = None,
        key_extractor: FairnessKeyExtractor | None = None,
        weight_provider: WeightProvider | None = None,
        disposition_sink: "AbandonedMessageSink | None" = None,
        connector_off_filter: "ConnectorOffFilter | None" = None,
        precision_filter: "PrecisionHandBack | None" = None,
        stage_admission: "StageAdmission | None" = None,
        priority_lane: "PriorityLane | None" = None,
        worker: "WorkerLoop | None" = None,
        fairness: IndexingFairness | None = None,
        stream_ages: "Callable[[], Awaitable[Mapping[str, int]]] | None" = None,
        *,
        dedupe: bool = True,
        work_may_begin: "asyncio.Event | None" = None,
    ) -> IMessagingConsumer:
        """Create a messaging consumer based on broker type.

        Args:
            logger: Logger instance
            config: Consumer configuration (Kafka or Redis Streams)
            broker_type: Message broker type (auto-detected if None)
            consumer_type: Consumer type (SIMPLE or INDEXING)
            dedupe: A simple consumer skips an event id it already finished (the shared inbox). False for a topic whose
                    handler is a stateless hint (the memory wake-ups): recording its unsigned ids would buy nothing.
            retry_manager: Optional RetryManager for persistent failure retry tracking.
                           If provided, the consumer will use failure-based retry semantics.
                           Otherwise, it may use broker-native retry mechanisms.
            producer: Optional producer for re-queueing failed messages (INDEXING consumers only).
                      Failed messages are published back to the same topic/stream for retry.
            governor: Optional ResourceGovernor (INDEXING consumers only). When provided,
                      the consumer routes parsing/indexing admission through its adaptive
                      gates instead of the static MAX_CONCURRENT_* semaphores.
            backpressure_coordinator: Optional BackpressureCoordinator (INDEXING consumers
                      only). When provided, the consumer pauses reading new messages
                      whenever a downstream service (parsing/docling/embedding) it shares
                      the coordinator with last signalled 429+Retry-After.
            fair_scheduler_config: Optional fair-scheduling config (INDEXING consumers only).
                      Defaults to the env-driven OSS config (``messaging_env.fair_scheduler_config()``)
                      when not provided -- the injection point for changing buffer sizing
                      without touching the consumer classes.
            key_extractor: Optional fairness-key extractor (INDEXING consumers only). Defaults
                      to a ``CompositeKeyExtractor`` over
                      ``fair_scheduler_config.key_fields`` (``orgId`` then
                      ``connectorId``: fair between customers, then between each
                      customer's individual connector syncs).
            weight_provider: Optional per-key DRR quantum provider (INDEXING consumers only),
                      for giving some keys a larger share than others. Defaults to a
                      flat quantum for every key.
            connector_off_filter: Optional (INDEXING consumers only). Settles, as they
                      are read, the record events the handler would only skip because
                      their connector is turned off or removed.
            precision_filter: Optional (INDEXING consumers only). Hands back, as they are read, the
                      events that write vectors while the embedding server's weight precision and
                      the indexes disagree.
            stream_ages: Optional (INDEXING consumers on Redis Streams only). Read before every trim
                      pass: the age limits of streams a reader outside PipesHub consumes.
            work_may_begin: Optional (INDEXING consumers only). The consumer connects and joins its
                      group in ``start``, and reads its first message once this is set.
            priority_lane: Optional (INDEXING consumers only). Makes this the consumer of
                      the priority topic: records are admitted ahead of the queued
                      backlog but under the lane's own caps and lease pools.

            fairness: Optional parts for the record consumer; ignored unless INDEXING with org and connector as the first key fields and no explicit extractor, weights, priority lane or stage admission.

        Returns:
            IMessagingConsumer instance
        """
        if broker_type is None:
            broker_type = get_message_broker_type()

        effective_fair_config = fair_scheduler_config or _fair_scheduler_config_from_env()
        if fairness is not None:
            if consumer_type != ConsumerType.INDEXING or any(x is not None for x in (key_extractor, weight_provider, stage_admission, priority_lane)):
                fairness = None
            elif not effective_fair_config.enabled or effective_fair_config.key_fields[:2] != FairSchedulerConfig().key_fields:
                # Levels below org and connector (a file, say) are the operator's to add; the extra parts bring their own key.
                logger.warning("Ignoring the record consumer's extra parts: fair scheduling is off or key fields are set")
                fairness = None
        if fairness is not None and not set(effective_fair_config.key_fields[2:]) <= set(fairness.key_fields):
            logger.warning(
                "Ignoring the record consumer's extra parts: their key fields %s drop levels of the configured key fields %s",
                fairness.key_fields, effective_fair_config.key_fields,
            )
            fairness = None
        if fairness is not None:
            effective_fair_config = dataclasses.replace(effective_fair_config, key_fields=fairness.key_fields)
            key_extractor, weight_provider = fairness.key_extractor, fairness.weights
            if fairness.extra_topics and config is not None:
                topics = [*config.topics, *(t for t in fairness.extra_topics if t not in config.topics)]
                config = (dataclasses.replace(config, topics=topics) if dataclasses.is_dataclass(config)
                          else config.model_copy(update={"topics": topics}))
        if priority_lane is not None:
            # The lane's per-org share is the fair scheduler's, and a priority record is not
            # ordered against its partition's others: its cap, not the partition, bounds it.
            effective_fair_config = dataclasses.replace(effective_fair_config, enabled=True, parallel_partitions=True)
        if stage_admission is not None:
            # Stage jobs are independent and serialised per job, so one partition may run
            # several at once; the stage's admission limit bounds concurrency, not the
            # topic's partition count. Parallel dispatch needs the fair scheduler's watermark.
            effective_fair_config = dataclasses.replace(effective_fair_config, enabled=True, parallel_partitions=True)
        effective_key_extractor = key_extractor or CompositeKeyExtractor(
            fields=effective_fair_config.key_fields
        )

        if broker_type == MessageBrokerType.REDIS:
            _reject_namespaced_redis_streams()
        if broker_type == MessageBrokerType.POSTGRES:
            if not isinstance(config, RedisStreamsConfig):
                raise TypeError(f"Expected RedisStreamsConfig, got {type(config).__name__}")
            return PgMessagingConsumer(
                logger,
                config,
                indexing=consumer_type == ConsumerType.INDEXING,
                disposition_sink=disposition_sink,
                concurrency_manager=concurrency_manager,
                stage_admission=stage_admission,
                priority_lane=priority_lane,
                worker=worker if consumer_type == ConsumerType.INDEXING else None,
                work_may_begin=work_may_begin if consumer_type == ConsumerType.INDEXING else None,
                precision_filter=precision_filter if consumer_type == ConsumerType.INDEXING else None,
                fairness=fairness,
                inbox=None if consumer_type == ConsumerType.INDEXING or not dedupe else shared_inbox(),
            )
        if broker_type == MessageBrokerType.KAFKA:
            if config is None:
                raise ValueError("Kafka consumer config is required")
            if not isinstance(config, KafkaConsumerConfig):
                raise TypeError(
                    f"Expected KafkaConsumerConfig, got {type(config).__name__}"
                )
            from app.services.messaging.kafka.consumer.consumer import (
                KafkaMessagingConsumer,
            )
            from app.services.messaging.kafka.consumer.indexing_consumer import (
                IndexingKafkaConsumer,
            )

            if consumer_type == ConsumerType.INDEXING:
                return IndexingKafkaConsumer(
                    logger,
                    config,
                    retry_manager,
                    producer,
                    concurrency_manager,
                    governor,
                    backpressure_coordinator,
                    fair_scheduler_config=effective_fair_config,
                    key_extractor=effective_key_extractor,
                    weight_provider=weight_provider,
                    disposition_sink=disposition_sink,
                    connector_off_filter=connector_off_filter,
                    precision_filter=precision_filter,
                    stage_admission=stage_admission,
                    priority_lane=priority_lane,
                    worker=worker,
                    work_may_begin=work_may_begin,
                    fairness=fairness,
                )
            return KafkaMessagingConsumer(logger, config, retry_manager, inbox=shared_inbox() if dedupe else None)
        else:
            if config is None:
                raise ValueError("Redis Streams config is required")
            if not isinstance(config, RedisStreamsConfig):
                raise TypeError(
                    f"Expected RedisStreamsConfig, got {type(config).__name__}"
                )
            if consumer_type == ConsumerType.INDEXING:
                return IndexingRedisStreamsConsumer(
                    logger,
                    config,
                    retry_manager,
                    producer,
                    concurrency_manager,
                    governor,
                    backpressure_coordinator,
                    fair_scheduler_config=effective_fair_config,
                    key_extractor=effective_key_extractor,
                    weight_provider=weight_provider,
                    disposition_sink=disposition_sink,
                    connector_off_filter=connector_off_filter,
                    precision_filter=precision_filter,
                    stage_admission=stage_admission,
                    priority_lane=priority_lane,
                    worker=worker,
                    work_may_begin=work_may_begin,
                    fairness=fairness,
                    stream_ages=stream_ages,
                )
            if config.broadcast:
                # Neither a retry manager nor an inbox: both answer redeliveries, and a broadcast
                # subscriber reads from a position it keeps in memory, so nothing is delivered twice.
                return RedisStreamsBroadcastConsumer(logger, config)
            return RedisStreamsConsumer(logger, config, retry_manager, inbox=shared_inbox() if dedupe else None)
