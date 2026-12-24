import { injectable, unmanaged } from 'inversify';
import { Kafka, Producer, Consumer, Message } from 'kafkajs';

import { KafkaError } from '../errors/kafka.errors';
import { Logger } from './logger.service';
import {
  KafkaConfig,
  IKafkaConnection,
  IKafkaProducer,
  IKafkaConsumer,
} from '../types/kafka.types';
import {
  IMessageProducer,
  IMessageConsumer,
  StreamMessage,
} from '../types/messaging.types';
import { BadRequestError } from '../errors/http.errors';
import {
  injectEnvelope,
  injectEnvelopeText,
  runWithRequestContext,
  contextFromEnvelope,
  newSystemRoot,
} from '../context/request-context';
import {
  EnvelopeRejected,
  isSigned,
  runWithEnvelope,
  signMessage,
  signableText,
} from '../context/envelope';
import {
  DocStoreReadOnlyError,
  isRetryableStoreError,
} from '../repositories/errors';
import { mongoStoreMoving, untilMongoWritable } from '../repositories/fence';
import { spawnDetached } from '../context/orgContext';
import { OUTAGE_ERROR_AFTER_MS, OutageLevel } from '../utils/outage-level';
import { withDeliveryHeartbeat } from './delivery-heartbeat';
import {
  announcePublished,
  announceUnparseable,
  consumeAnnounced,
  parseAnnounced,
} from './broker-events';

/** Sign (when enabled) only where the topic is known. */
function signIfTopic(
  topic: string | undefined,
  value: Record<string, unknown>,
): Record<string, unknown> {
  return topic === undefined ? value : signMessage(topic, value);
}

/** A text message signed as an object when it can be; otherwise the text itself, sent as before. */
function signedText(value: unknown, topic: string | undefined): unknown {
  const text = topic === undefined ? null : signableText(value);
  if (!text || topic === undefined) return injectEnvelopeText(value);
  const signed = signMessage(topic, injectEnvelope(text));
  return isSigned(signed) ? signed : injectEnvelopeText(value);
}

@injectable()
export abstract class BaseKafkaConnection implements IKafkaConnection {
  protected kafka!: Kafka;
  protected isInitialized = false;

  constructor(
    @unmanaged() protected readonly config: KafkaConfig,
    @unmanaged() protected readonly logger: Logger,
  ) {
    this.initializeKafka();
  }

  private initializeKafka(): void {
    try {
      this.kafka = new Kafka({
        clientId: this.config.clientId,
        brokers: this.config.brokers,
        ssl: this.config.ssl,
        sasl: this.config.sasl,
      });
    } catch (error) {
      throw new KafkaError('Failed to initialize Kafka', {
        clientId: this.config.clientId,
        details: (error as Error).message,
      });
    }
  }

  abstract connect(): Promise<void>;
  abstract disconnect(): Promise<void>;
  abstract healthCheck(): Promise<boolean>;

  isConnected(): boolean {
    return this.isInitialized;
  }

  protected async ensureConnection(): Promise<void> {
    if (!this.isConnected()) {
      await this.connect();
    }
  }
}

@injectable()
export abstract class BaseKafkaProducerConnection
  extends BaseKafkaConnection
  implements IKafkaProducer, IMessageProducer
{
  protected producer: Producer;
  private readonly healthOutage = new OutageLevel(OUTAGE_ERROR_AFTER_MS, {
    seesRecovery: true,
  });

  constructor(@unmanaged() config: KafkaConfig, @unmanaged() logger: Logger) {
    super(config, logger);
    this.producer = this.kafka.producer({
      allowAutoTopicCreation: true,
      transactionTimeout: 30000,
    });
  }

  async connect(): Promise<void> {
    try {
      if (!this.isInitialized) {
        await this.producer.connect();
        this.isInitialized = true;
        this.logger.info('Successfully connected Kafka producer');
      }
    } catch (error) {
      this.isInitialized = false;
      throw new KafkaError('Failed to connect Kafka producer', {
        details: (error as Error).message,
      });
    }
  }

  async disconnect(): Promise<void> {
    try {
      if (this.isInitialized) {
        await this.producer.disconnect();
        this.isInitialized = false;
        this.logger.info('Successfully disconnected Kafka producer');
      }
    } catch (error) {
      this.logger.error('Error disconnecting Kafka producer', {
        error: (error as Error).message,
      });
    }
  }

  async publish<T>(topic: string, message: StreamMessage<T>): Promise<void> {
    await this.ensureConnection();
    await this.sendToKafka(
      topic,
      [this.formatMessage(message, topic)],
      [message.value],
    );
  }

  async publishBatch<T>(
    topic: string,
    messages: StreamMessage<T>[],
  ): Promise<void> {
    await this.ensureConnection();
    await this.sendToKafka(
      topic,
      messages.map((msg) => this.formatMessage(msg, topic)),
      messages.map((msg) => msg.value),
    );
  }

  async healthCheck(): Promise<boolean> {
    try {
      await this.ensureConnection();
      await this.publish('health-check', {
        key: 'health-check',
        value: {
          type: 'HEALTH_CHECK',
          timestamp: Date.now(),
        },
      });
      this.healthOutage.recovered();
      return true;
    } catch (error) {
      this.logger[this.healthOutage.failed()](
        'Kafka producer health check failed',
        {
          error: (error as Error).message,
          down_ms: this.healthOutage.downMs(),
        },
      );
      return false;
    }
  }

  protected formatMessage<T>(
    message: StreamMessage<T>,
    topic?: string,
  ): {
    key: string;
    value: string;
    headers?: Record<string, string>;
  } {
    // Stamp the trace id into the JSON envelope (only when value is an object).
    const value =
      message.value &&
      typeof message.value === 'object' &&
      !Array.isArray(message.value)
        ? signIfTopic(
            topic,
            injectEnvelope({ ...(message.value as Record<string, unknown>) }),
          )
        : signedText(message.value, topic);
    return {
      key: message.key,
      value: JSON.stringify(value),
      headers: message.headers,
    };
  }

  /** `values`: the unformatted value of each message, read only for its type. */
  private async sendToKafka(
    topic: string,
    messages: Message[],
    values: readonly unknown[],
  ): Promise<void> {
    const startedAt = process.hrtime.bigint();
    try {
      await this.producer.send({
        topic,
        messages,
      });
      announcePublished('kafka', topic, values, true, startedAt);
      this.logger.debug('Successfully published to Kafka', {
        topic,
        messageCount: messages.length,
      });
    } catch (error) {
      announcePublished('kafka', topic, values, false, startedAt);
      throw new KafkaError(`Error publishing to Kafka topic ${topic}`, {
        topic,
        messageCount: messages.length,
        details: (error as Error).message,
      });
    }
  }
}

@injectable()
export abstract class BaseKafkaConsumerConnection
  extends BaseKafkaConnection
  implements IKafkaConsumer, IMessageConsumer
{
  protected consumer: Consumer;
  private readonly groupId: string;
  private readonly healthOutage = new OutageLevel(OUTAGE_ERROR_AFTER_MS, {
    seesRecovery: true,
  });
  // A partition whose message keeps coming back failed: retried with no give-up, so it alerts once it has lasted.
  private readonly stuckPartitions = new Map<string, OutageLevel>();

  constructor(@unmanaged() config: KafkaConfig, @unmanaged() logger: Logger) {
    super(config, logger);
    this.groupId = config.groupId ?? `${config.clientId ?? 'default'}-group`;
    this.consumer = this.kafka.consumer({
      groupId: this.groupId,
      maxWaitTimeInMs: 5000,
      ...(config.sessionTimeout !== undefined && {
        sessionTimeout: config.sessionTimeout,
      }),
      ...(config.rebalanceTimeout !== undefined && {
        rebalanceTimeout: config.rebalanceTimeout,
      }),
      retry: {
        initialRetryTime: config.initialRetryTime ?? 100,
        maxRetryTime: config.maxRetryTime ?? 30000,
        retries: config.maxRetries ?? 8,
      },
    });
  }

  async connect(): Promise<void> {
    try {
      if (!this.isInitialized) {
        await this.consumer.connect();
        this.isInitialized = true;
        this.logger.info('Successfully connected Kafka consumer');
      }
    } catch (error) {
      this.isInitialized = false;
      throw new KafkaError('Failed to connect Kafka consumer', {
        details: (error as Error).message,
      });
    }
  }

  async disconnect(): Promise<void> {
    try {
      if (this.isInitialized) {
        await this.consumer.disconnect();
        this.isInitialized = false;
        this.logger.info('Successfully disconnected Kafka consumer');
      }
    } catch (error) {
      this.logger.error('Error disconnecting Kafka consumer', {
        error: (error as Error).message,
      });
    }
  }

  async subscribe(topics: string[], fromBeginning = false): Promise<void> {
    await this.ensureConnection();
    try {
      await Promise.all(
        topics.map((topic) =>
          this.consumer.subscribe({ topic, fromBeginning }),
        ),
      );
      this.logger.info('Successfully subscribed to topics', { topics });
    } catch (error) {
      throw new KafkaError('Failed to subscribe to topics', {
        topics,
        details: (error as Error).message,
      });
    }
  }

  async consume<T>(
    handler: (message: StreamMessage<T>) => Promise<void>,
  ): Promise<void> {
    await this.ensureConnection();
    const manualCommit = this.config.manualCommit === true;
    try {
      // The runner outlives this call: it must not keep the caller's org context.
      await spawnDetached(() =>
        this.consumer.run({
          autoCommit: !manualCommit,
          ...(this.config.partitionsConsumedConcurrently !== undefined && {
            partitionsConsumedConcurrently:
              this.config.partitionsConsumedConcurrently,
          }),
          eachMessage: async (payload) => {
            const { topic, partition, message } = payload;
            // a store move (F3): pause this partition until the store takes writes again. The throw keeps the offset uncommitted, so
            // the message comes again on resume (https://kafka.js.org/docs/consuming: pause inside eachMessage, then rethrow).
            if (await mongoStoreMoving()) {
              const resume = payload.pause();
              void spawnDetached(() =>
                untilMongoWritable(() => this.isConnected()).then(resume),
              );
              throw new DocStoreReadOnlyError();
            }
            let handling = false;
            try {
              const delivery = {
                broker: 'kafka' as const,
                topic,
                publishedAtMs: message.timestamp,
              };
              if (!message.value) {
                announceUnparseable(delivery);
                throw new BadRequestError('Empty message value');
              }

              const parsedValue = parseAnnounced(
                delivery,
                message.value.toString(),
              );
              const parsedMessage: StreamMessage<T> = {
                key: message.key?.toString() ?? '',
                value: parsedValue as T,
              };

              // Carry the producer's trace id and org into consumer-side logs.
              handling = true;
              await consumeAnnounced(
                {
                  broker: 'kafka',
                  topic,
                  value: parsedValue,
                  publishedAtMs: message.timestamp,
                  retried: isRetryableStoreError,
                },
                () =>
                  withDeliveryHeartbeat(
                    () => payload.heartbeat(),
                    () =>
                      runWithRequestContext(
                        contextFromEnvelope(parsedValue, newSystemRoot),
                        () =>
                          runWithEnvelope<T, unknown>(
                            topic,
                            parsedValue as T,
                            (value) => handler({ ...parsedMessage, value }),
                            this.groupId,
                          ),
                      ),
                  ),
              );
            } catch (error) {
              // A store that is frozen or away is not a bad message: let KafkaJS see the failure so the offset is not committed.
              // A handler that failed leaves the offset uncommitted, so the message comes back. An unreadable message is
              // skipped, and so is a refused one (as with auto-commit, and on the other brokers): it would be refused
              // every time it came back, and nothing behind it on its partition would be delivered.
              const again =
                isRetryableStoreError(error) ||
                (manualCommit &&
                  handling &&
                  !(error instanceof EnvelopeRejected));
              // Delivered again: a WARNING, and one ERROR once the partition has been stuck on failures for 30 s (KafkaJS
              // retries it with no give-up). Skipped: nothing else records the message, so an ERROR.
              const stuck = again
                ? this.stuckPartition(topic, partition)
                : undefined;
              this.logger[stuck ? stuck.failed() : 'error'](
                'Error processing message',
                {
                  topic,
                  partition,
                  offset: message.offset,
                  messageKey: message.key?.toString(),
                  error: (error as Error).message,
                  ...(stuck && { stuck_ms: stuck.downMs() }),
                },
              );
              if (again) throw error;
            }
            this.stuckPartitions.delete(`${topic}:${partition}`);
            if (manualCommit) {
              await this.consumer.commitOffsets([
                {
                  topic,
                  partition,
                  offset: String(Number(message.offset) + 1),
                },
              ]);
            }
          },
        }),
      );
    } catch (error) {
      throw new KafkaError('Failed to start message consumption', {
        details: (error as Error).message,
      });
    }
  }

  private stuckPartition(topic: string, partition: number): OutageLevel {
    const key = `${topic}:${partition}`;
    let stuck = this.stuckPartitions.get(key);
    if (!stuck) {
      stuck = new OutageLevel(OUTAGE_ERROR_AFTER_MS, { seesRecovery: true });
      this.stuckPartitions.set(key, stuck);
    }
    return stuck;
  }

  pause(topics: string[]): void {
    topics.forEach((topic) => {
      this.consumer.pause([{ topic }]);
      this.logger.debug('Paused consumption', { topic });
    });
  }

  resume(topics: string[]): void {
    topics.forEach((topic) => {
      this.consumer.resume([{ topic }]);
      this.logger.debug('Resumed consumption', { topic });
    });
  }

  async healthCheck(): Promise<boolean> {
    try {
      await this.ensureConnection();
      this.healthOutage.recovered();
      return true;
    } catch (error) {
      this.logger[this.healthOutage.failed()](
        'Kafka consumer health check failed',
        {
          error: (error as Error).message,
          down_ms: this.healthOutage.downMs(),
        },
      );
      return false;
    }
  }
}
