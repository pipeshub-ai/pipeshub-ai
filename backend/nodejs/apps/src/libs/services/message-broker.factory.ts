import { Logger } from './logger.service';
import { KafkaConfig } from '../types/kafka.types';
import {
  IMessageAdmin,
  IMessageProducer,
  IMessageConsumer,
  MessageBrokerType,
  RedisConfig,
  RedisBrokerConfig,
  TopicDefinition,
} from '../types/messaging.types';
import {
  BaseKafkaProducerConnection,
  BaseKafkaConsumerConnection,
} from './kafka.service';
import { KafkaAdminService, REQUIRED_TOPICS } from './kafka-admin.service';
import {
  BaseRedisStreamsProducerConnection,
  BaseRedisStreamsConsumerConnection,
  RedisStreamsAdminService,
  RedisStreamsBroadcastConsumer,
} from './redis-streams.service';
import {
  BasePgQueueProducerConnection,
  BasePgQueueConsumerConnection,
  PgQueueAdminService,
  PgQueueConsumerConfig,
} from './pg-queue.service';
import { AppConfig } from '../../modules/tokens_manager/config/config';
import { MAIL_CONSUMER_LIVENESS_MS } from '../../modules/mail/types/mail-event.types';
import { loadMessagingEnv } from '../config/messaging.env';
import { MESSAGING_ERRORS } from '../constants/messaging.constants';

export { REQUIRED_TOPICS } from './kafka-admin.service';

export type ResolvedMessageBrokerConfig =
  | { type: MessageBrokerType.POSTGRES }
  | { type: MessageBrokerType.KAFKA; kafka: KafkaConfig }
  | { type: MessageBrokerType.REDIS; redis: RedisBrokerConfig };

export function getMessageBrokerType(): MessageBrokerType {
  const { messageBrokerRaw } = loadMessagingEnv();
  const brokerType = messageBrokerRaw.toLowerCase();
  const known = Object.values(MessageBrokerType).find((t) => t === brokerType);
  if (known === undefined) {
    throw new Error(MESSAGING_ERRORS.unsupportedBrokerType(brokerType));
  }
  return known;
}

class ConcreteKafkaProducer extends BaseKafkaProducerConnection {}

class ConcreteKafkaConsumer extends BaseKafkaConsumerConnection {}

class ConcretePgProducer extends BasePgQueueProducerConnection {}

class ConcretePgConsumer extends BasePgQueueConsumerConnection {}

class ConcreteRedisProducer extends BaseRedisStreamsProducerConnection {}

class ConcreteRedisConsumer extends BaseRedisStreamsConsumerConnection {}

function createMessageProducerByParts(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
): IMessageProducer {
  if (brokerType === MessageBrokerType.POSTGRES) {
    return new ConcretePgProducer(logger);
  }
  if (brokerType === MessageBrokerType.KAFKA) {
    if (!kafkaConfig) {
      throw new Error(MESSAGING_ERRORS.kafkaConfigRequired);
    }
    return new ConcreteKafkaProducer(kafkaConfig, logger);
  }
  if (!redisConfig) {
    throw new Error(MESSAGING_ERRORS.redisConfigRequired);
  }
  return new ConcreteRedisProducer(redisConfig, logger);
}

function createMessageConsumerByParts(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
  pgConfig: PgQueueConsumerConfig = {},
): IMessageConsumer {
  if (brokerType === MessageBrokerType.POSTGRES) {
    return new ConcretePgConsumer(pgConfig, logger);
  }
  if (brokerType === MessageBrokerType.KAFKA) {
    if (!kafkaConfig) {
      throw new Error(MESSAGING_ERRORS.kafkaConfigRequired);
    }
    return new ConcreteKafkaConsumer(kafkaConfig, logger);
  }
  if (!redisConfig) {
    throw new Error(MESSAGING_ERRORS.redisConfigRequired);
  }
  return new ConcreteRedisConsumer(redisConfig, logger);
}

function createMessageAdminByParts(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
): IMessageAdmin {
  if (brokerType === MessageBrokerType.POSTGRES) {
    return new PgQueueAdminService();
  }
  if (brokerType === MessageBrokerType.KAFKA) {
    if (!kafkaConfig) {
      throw new Error(MESSAGING_ERRORS.kafkaConfigRequired);
    }
    return new KafkaAdminService(kafkaConfig, logger);
  }
  if (!redisConfig) {
    throw new Error(MESSAGING_ERRORS.redisConfigRequired);
  }
  return new RedisStreamsAdminService(redisConfig, logger);
}

export function resolveMessageBrokerConfig(
  appConfig: AppConfig,
): ResolvedMessageBrokerConfig {
  const brokerType = getMessageBrokerType();
  if (brokerType === MessageBrokerType.KAFKA) {
    if (appConfig.kafka.brokers.length === 0) {
      throw new Error(MESSAGING_ERRORS.kafkaBrokersRequired);
    }
    const kafka: KafkaConfig = {
      type: MessageBrokerType.KAFKA,
      ...appConfig.kafka,
    };
    return { type: MessageBrokerType.KAFKA, kafka };
  }
  if (brokerType === MessageBrokerType.POSTGRES) {
    return { type: MessageBrokerType.POSTGRES };
  }
  if (appConfig.redis.host === '') {
    throw new Error(MESSAGING_ERRORS.redisHostRequired);
  }
  return {
    type: MessageBrokerType.REDIS,
    redis: buildRedisBrokerConfig(appConfig.redis),
  };
}

function resolvedToParts(resolved: ResolvedMessageBrokerConfig): {
  brokerType: MessageBrokerType;
  kafka: KafkaConfig | undefined;
  redis: RedisBrokerConfig | undefined;
} {
  if (resolved.type === MessageBrokerType.POSTGRES) {
    return {
      brokerType: MessageBrokerType.POSTGRES,
      kafka: undefined,
      redis: undefined,
    };
  }
  if (resolved.type === MessageBrokerType.KAFKA) {
    return {
      brokerType: MessageBrokerType.KAFKA,
      kafka: resolved.kafka,
      redis: undefined,
    };
  }
  return {
    brokerType: MessageBrokerType.REDIS,
    kafka: undefined,
    redis: resolved.redis,
  };
}

export function createMessageProducer(
  resolved: ResolvedMessageBrokerConfig,
  logger: Logger,
): IMessageProducer {
  const { brokerType, kafka, redis } = resolvedToParts(resolved);
  return createMessageProducerByParts(brokerType, kafka, redis, logger);
}

export function createMessageConsumer(
  resolved: ResolvedMessageBrokerConfig,
  logger: Logger,
): IMessageConsumer {
  const { brokerType, kafka, redis } = resolvedToParts(resolved);
  return createMessageConsumerByParts(brokerType, kafka, redis, logger);
}

/**
 * A subscriber that sees every message of its topics, whatever else
 * subscribes (a work-queue consumer shares them with its group instead).
 * Redis Streams: it holds no consumer group, so a process that dies leaves
 * nothing on the server. Kafka: a group of its own, `identity`, which must
 * differ per process; the broker removes it once the process is gone and its
 * offsets expire. PostgreSQL: an ephemeral group `identity`, which the queue's
 * sweep removes once its consumer stops polling.
 */
export function createBroadcastMessageConsumer(
  resolved: ResolvedMessageBrokerConfig,
  logger: Logger,
  identity: string,
): IMessageConsumer {
  if (resolved.type === MessageBrokerType.KAFKA) {
    return new ConcreteKafkaConsumer(
      { ...resolved.kafka, clientId: identity, groupId: identity },
      logger,
    );
  }
  if (resolved.type === MessageBrokerType.POSTGRES) {
    // An ephemeral group of its own: it starts at the tail and the queue drops it once the process stops polling.
    return new ConcretePgConsumer(
      { clientId: identity, groupId: identity, ephemeral: true },
      logger,
    );
  }
  return new RedisStreamsBroadcastConsumer(
    { ...resolved.redis, clientId: identity },
    logger,
  );
}

export function createMessageAdmin(
  resolved: ResolvedMessageBrokerConfig,
  logger: Logger,
): IMessageAdmin {
  const { brokerType, kafka, redis } = resolvedToParts(resolved);
  return createMessageAdminByParts(brokerType, kafka, redis, logger);
}

/** The notification consumer's group on every broker; the consumer opens a message sent as text under it too. */
export const NOTIFICATION_CONSUMER_GROUP = 'notification-consumer-group';
const NOTIFICATION_CLIENT_ID = 'notification-consumer';
// Above the longest one message can take: the consumer retries a failed
// delivery for about 30 s, then tries once more and re-queues it.
const NOTIFICATION_CONSUMER_LIVENESS_MS = 120_000;

/** Settings a dedicated consumer adds to its broker's (none by default). */
export interface DedicatedConsumerTuning {
  kafka?: Partial<KafkaConfig>;
  redis?: Partial<RedisBrokerConfig>;
  /**
   * PostgreSQL: run in the caller's own group. Without it a dedicated consumer keeps the group it has always used on
   * this broker, the notifications' (an existing install's pending deliveries live there, and a new group would start
   * at the tail without them).
   */
  postgresOwnGroup?: boolean;
  /** PostgreSQL settings on top of the group (which `postgresOwnGroup` picks). */
  pg?: Partial<Omit<PgQueueConsumerConfig, 'clientId' | 'groupId'>>;
}

/** A consumer in its own consumer group (Kafka) / stream group (Redis), so it sees every message. */
export function createDedicatedMessageConsumer(
  appConfig: AppConfig,
  logger: Logger,
  clientId: string,
  groupId: string,
  tuning: DedicatedConsumerTuning = {},
): IMessageConsumer {
  const resolved = resolveMessageBrokerConfig(appConfig);
  if (resolved.type === MessageBrokerType.POSTGRES) {
    return createMessageConsumerByParts(
      MessageBrokerType.POSTGRES,
      undefined,
      undefined,
      logger,
      {
        ...(tuning.postgresOwnGroup === true
          ? { clientId, groupId }
          : {
              clientId: NOTIFICATION_CLIENT_ID,
              groupId: NOTIFICATION_CONSUMER_GROUP,
            }),
        ...tuning.pg,
      },
    );
  }
  if (resolved.type === MessageBrokerType.KAFKA) {
    const kafka: KafkaConfig = {
      ...resolved.kafka,
      clientId,
      groupId,
      ...tuning.kafka,
    };
    return createMessageConsumerByParts(
      MessageBrokerType.KAFKA,
      kafka,
      undefined,
      logger,
    );
  }
  const redis: RedisBrokerConfig = {
    ...buildRedisBrokerConfig(appConfig.redis, { clientId, groupId }),
    ...tuning.redis,
  };
  return createMessageConsumerByParts(
    MessageBrokerType.REDIS,
    undefined,
    redis,
    logger,
  );
}

/** Dedicated consumer group/stream group for the notification topic (Kafka + Redis). */
export function createNotificationMessageConsumer(
  appConfig: AppConfig,
  logger: Logger,
): IMessageConsumer {
  return createDedicatedMessageConsumer(
    appConfig,
    logger,
    NOTIFICATION_CLIENT_ID,
    NOTIFICATION_CONSUMER_GROUP,
    {
      kafka: {
        manualCommit: true,
        sessionTimeout: NOTIFICATION_CONSUMER_LIVENESS_MS,
        rebalanceTimeout: NOTIFICATION_CONSUMER_LIVENESS_MS,
      },
      redis: {
        claimMinIdleMs: NOTIFICATION_CONSUMER_LIVENESS_MS,
        // As for mail: a batch would idle later entries into a reclaim while one is retried.
        readCount: 1,
      },
    },
  );
}

export const CITATION_VERIFY_CONSUMER_GROUP = 'citation-verify';
/** The citation consumer's liveness: the Kafka session and rebalance, the Redis claim idle. Its handler stays inside. */
export const CITATION_VERIFY_LIVENESS_MS = NOTIFICATION_CONSUMER_LIVENESS_MS;

/**
 * The citation checks' `recordIndexed` consumer (MEM-V2-CIT-3b), a work queue in a group of its own on every broker.
 * A failed handler must come back, never be committed as done: Kafka commits by hand, and the liveness is the
 * notification consumer's, above the handler's bounded attempts.
 */
export function createCitationVerifyMessageConsumer(
  appConfig: AppConfig,
  logger: Logger,
): IMessageConsumer {
  return createDedicatedMessageConsumer(
    appConfig,
    logger,
    CITATION_VERIFY_CONSUMER_GROUP,
    CITATION_VERIFY_CONSUMER_GROUP,
    {
      kafka: {
        manualCommit: true,
        sessionTimeout: NOTIFICATION_CONSUMER_LIVENESS_MS,
        rebalanceTimeout: NOTIFICATION_CONSUMER_LIVENESS_MS,
      },
      redis: {
        claimMinIdleMs: NOTIFICATION_CONSUMER_LIVENESS_MS,
        readCount: 1,
      },
      postgresOwnGroup: true,
      pg: {
        claimMinIdleMs: NOTIFICATION_CONSUMER_LIVENESS_MS,
      },
    },
  );
}

/**
 * Refuse `REDIS_KEY_NAMESPACE` + `MESSAGE_BROKER=redis` (R9).
 *
 * The namespace isolates KV keys, the cache-invalidation channel, and the
 * BullMQ queue prefix -- but NOT Redis Streams. Stream names round-trip
 * through `XREADGROUP` into `XACK`, and the indexing consumer derives lane
 * numbers from them, so prefixing them is a change with real message-loss
 * risk that has to land on its own.
 *
 * Until it does, two releases pointed at one endpoint share every stream
 * *and* consumer group, so a message produced by release A can be delivered
 * to release B's consumer and acked there -- A never sees it. Setting the
 * namespace is an explicit request for isolation, so failing fast is the
 * honest answer; silently not isolating routes work to the wrong deployment.
 *
 * Mirrors `_reject_namespaced_redis_streams` in
 * `backend/python/app/services/messaging/messaging_factory.py`.
 */
function rejectNamespacedRedisStreams(): void {
  const namespace = (process.env.REDIS_KEY_NAMESPACE ?? '').trim();
  if (namespace) {
    throw new Error(
      `REDIS_KEY_NAMESPACE='${namespace}' does not isolate Redis Streams, so ` +
        "two deployments sharing this endpoint would consume each other's " +
        'messages. Use a separate Redis/Valkey instance per deployment for ' +
        'MESSAGE_BROKER=redis, or switch to MESSAGE_BROKER=kafka.',
    );
  }
}

const MAIL_CONSUMER_GROUP = 'mail-consumer-group';
const MAIL_CLIENT_ID = 'mail-consumer';

/** Dedicated consumer group/stream group for the mail topic (Kafka + Redis). */
export function createMailMessageConsumer(
  appConfig: AppConfig,
  logger: Logger,
): IMessageConsumer {
  const resolved = resolveMessageBrokerConfig(appConfig);
  if (resolved.type === MessageBrokerType.POSTGRES) {
    return createMessageConsumerByParts(
      MessageBrokerType.POSTGRES,
      undefined,
      undefined,
      logger,
      {
        clientId: MAIL_CLIENT_ID,
        groupId: MAIL_CONSUMER_GROUP,
        claimMinIdleMs: MAIL_CONSUMER_LIVENESS_MS,
        readCount: 1,
      },
    );
  }
  if (resolved.type === MessageBrokerType.KAFKA) {
    const kafka: KafkaConfig = {
      ...resolved.kafka,
      clientId: MAIL_CLIENT_ID,
      groupId: MAIL_CONSUMER_GROUP,
      sessionTimeout: MAIL_CONSUMER_LIVENESS_MS,
      rebalanceTimeout: MAIL_CONSUMER_LIVENESS_MS,
    };
    return createMessageConsumerByParts(
      MessageBrokerType.KAFKA,
      kafka,
      undefined,
      logger,
    );
  }
  const redis: RedisBrokerConfig = {
    ...buildRedisBrokerConfig(appConfig.redis, {
      clientId: MAIL_CLIENT_ID,
      groupId: MAIL_CONSUMER_GROUP,
    }),
    claimMinIdleMs: MAIL_CONSUMER_LIVENESS_MS,
    // A batch would idle later entries past claimMinIdleMs while earlier
    // sends run, letting a replica that starts up reclaim and resend them.
    readCount: 1,
  };
  return createMessageConsumerByParts(
    MessageBrokerType.REDIS,
    undefined,
    redis,
    logger,
  );
}

export function buildRedisBrokerConfig(
  redisConfig: RedisConfig,
  options?: { clientId?: string; groupId?: string },
): RedisBrokerConfig {
  rejectNamespacedRedisStreams();
  const env = loadMessagingEnv();
  return {
    type: MessageBrokerType.REDIS,
    host: redisConfig.host,
    port: redisConfig.port,
    password: redisConfig.password,
    db: redisConfig.db,
    maxLen:
      env.redisStreamsRetentionMode === 'maxlen'
        ? env.redisStreamsMaxLen
        : undefined,
    clientId: options?.clientId,
    groupId: options?.groupId,
  };
}

export function createMessageProducerFromConfig(
  appConfig: AppConfig,
  logger: Logger,
): IMessageProducer {
  return createMessageProducer(resolveMessageBrokerConfig(appConfig), logger);
}

export async function ensureMessageTopicsExist(
  resolved: ResolvedMessageBrokerConfig,
  logger: Logger,
  topics?: TopicDefinition[],
): Promise<void> {
  await createMessageAdmin(resolved, logger).ensureTopicsExist(
    topics ?? REQUIRED_TOPICS,
  );
}

export async function ensureMessageTopicsExistFromConfig(
  appConfig: AppConfig,
  logger: Logger,
  topics?: TopicDefinition[],
): Promise<void> {
  await ensureMessageTopicsExist(
    resolveMessageBrokerConfig(appConfig),
    logger,
    topics,
  );
}

/** @internal Low-level factory for tests and advanced callers */
export function createMessageProducerForBrokerType(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
): IMessageProducer {
  return createMessageProducerByParts(
    brokerType,
    kafkaConfig,
    redisConfig,
    logger,
  );
}

/** @internal */
export function createMessageConsumerForBrokerType(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
): IMessageConsumer {
  return createMessageConsumerByParts(
    brokerType,
    kafkaConfig,
    redisConfig,
    logger,
  );
}

/** @internal */
export function createMessageAdminForBrokerType(
  brokerType: MessageBrokerType,
  kafkaConfig: KafkaConfig | undefined,
  redisConfig: RedisBrokerConfig | undefined,
  logger: Logger,
): IMessageAdmin {
  return createMessageAdminByParts(
    brokerType,
    kafkaConfig,
    redisConfig,
    logger,
  );
}
