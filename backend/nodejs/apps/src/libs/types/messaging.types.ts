export enum MessageBrokerType {
  KAFKA = 'kafka',
  REDIS = 'redis',
  POSTGRES = 'postgres',
}

/**
 * Canonical broker topics used across Kafka and Redis Streams in this codebase.
 */
export enum BrokerTopic {
  RECORD_EVENTS = 'record-events',
  RECORD_TITLE_EVENTS = 'record-title-events',
  RECORD_EVENTS_PRIORITY = 'record-events-priority',
  CODE_GRAPH_EVENTS = 'code-graph-events',
  ENTITY_EVENTS = 'entity-events',
  AI_CONFIG_EVENTS = 'ai-config-events',
  SYNC_EVENTS = 'sync-events',
  HEALTH_CHECK = 'health-check',
  TOKEN_EVENTS = 'token-events',
  NOTIFICATION = 'notification',
  AGENT_RUN_EVENTS = 'agent-run-events',
  MAIL_EVENTS = 'mail-events',
  CONTROL_PLANE_EVENTS = 'control-plane-events',
  MEMORY_INDEX_EVENTS = 'memory-index-events',
  CONVERSATION_CHANGES = 'conversation-changes',
}

/**
 * The payload of a memory projector wake-up (Python `Topic.MEMORY_INDEX_EVENTS`), published in the standard signed
 * event envelope like the other event topics (the Python handler takes the org from the envelope's verified
 * context): the partition only. The projector reads what changed from memory's rows itself, so a wake-up carries
 * no item, text or id beyond the partition, and a redelivered or lost one is harmless.
 */
export interface MemoryIndexWakeUp {
  orgId: string;
  /** `person:<userId>` or `team:<teamId>`. */
  partitionKey: string;
}

/**
 * Topic -> payload mapping.
 * Notes:
 * - `record-events` / `entity-events` / `sync-events` are currently published as JSON strings.
 * - Token/notification payloads remain broad until all producers/consumers are migrated to shared event contracts.
 */
export interface BrokerTopicPayloadMap {
  [BrokerTopic.RECORD_EVENTS]: string;
  [BrokerTopic.RECORD_TITLE_EVENTS]: string;
  [BrokerTopic.RECORD_EVENTS_PRIORITY]: string;
  [BrokerTopic.CODE_GRAPH_EVENTS]: string;
  [BrokerTopic.ENTITY_EVENTS]: string;
  [BrokerTopic.AI_CONFIG_EVENTS]: string;
  [BrokerTopic.SYNC_EVENTS]: string;
  [BrokerTopic.HEALTH_CHECK]: { type: string; timestamp: number };
  [BrokerTopic.TOKEN_EVENTS]: Record<string, unknown>;
  [BrokerTopic.NOTIFICATION]: Record<string, unknown>;
  [BrokerTopic.AGENT_RUN_EVENTS]: string;
  [BrokerTopic.MAIL_EVENTS]: Record<string, unknown>;
  [BrokerTopic.CONTROL_PLANE_EVENTS]: string;
  [BrokerTopic.MEMORY_INDEX_EVENTS]: string;
  [BrokerTopic.CONVERSATION_CHANGES]: string;
}

export interface MessageBrokerConfig {
  type: MessageBrokerType;
  clientId?: string;
  groupId?: string;
  maxRetries?: number;
  initialRetryTime?: number;
  maxRetryTime?: number;
}

export interface KafkaBrokerConfig extends MessageBrokerConfig {
  type: MessageBrokerType.KAFKA;
  brokers: string[];
  sasl?: {
    mechanism: string;
    username: string;
    password: string;
  };
  ssl?: boolean;
}

export interface RedisConfig {
  host: string;
  port: number;
  username?: string;
  password?: string;
  tls?: boolean;
  db?: number;
}

export interface RedisBrokerConfig extends MessageBrokerConfig {
  type: MessageBrokerType.REDIS;
  host: string;
  port: number;
  password?: string;
  db?: number;
  maxLen?: number;
  // A pending entry idle this long is reclaimed by another consumer; it must
  // exceed the longest handler run or in-progress messages get replayed.
  claimMinIdleMs?: number;
  // Entries fetched per read or reclaim. Every fetched entry starts idling in
  // the pending list at once, so a slow handler wants a small batch.
  readCount?: number;
  /** How long one read waits for a message; also how long a stop waits for the loop. */
  blockMs?: number;
  /** Deliveries of one message (the first read and each reclaim) before it is set aside. */
  maxDeliveries?: number;
}

/** A consumer-group name an earlier build created, and the consumer name that build read the group with. */
export interface HistoricalGroupFormat {
  name: RegExp;
  consumer(group: string): string;
}

/**
 * Leftover consumer groups of one topic. A group is removed only when it is
 * provably an earlier build's (its name has one of `formats` and every
 * consumer it has carries that format's name) and every consumer is idle for
 * `idleMs`.
 */
export interface IdleGroupSweep {
  topic: string;
  formats: readonly HistoricalGroupFormat[];
  idleMs: number;
}

/** `left`: the topic's groups that could not be proven an earlier build's, which are never touched. */
export interface IdleGroupSweepResult {
  removed: string[];
  left: string[];
}

export interface StreamMessage<T> {
  key: string;
  value: T;
  headers?: Record<string, string>;
}

export type StreamMessageForTopic<TTopic extends BrokerTopic> = StreamMessage<
  BrokerTopicPayloadMap[TTopic]
>;

export interface TopicDefinition {
  topic: string;
  /** Partitions to create the topic with. */
  numPartitions?: number;
  replicationFactor?: number;
  /** Also raise an existing topic to numPartitions (never lowers it). */
  growExisting?: boolean;
}

export interface IMessageProducer {
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  isConnected(): boolean;
  publish<T>(topic: string, message: StreamMessage<T>): Promise<void>;
  publishBatch<T>(topic: string, messages: StreamMessage<T>[]): Promise<void>;
  healthCheck(): Promise<boolean>;
}

export interface IMessageConsumer {
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  isConnected(): boolean;
  subscribe(topics: string[], fromBeginning?: boolean): Promise<void>;
  consume<T>(
    handler: (message: StreamMessage<T>) => Promise<void>,
  ): Promise<void>;
  pause(topics: string[]): void;
  resume(topics: string[]): void;
  healthCheck(): Promise<boolean>;
}

export interface IMessageAdmin {
  ensureTopicsExist(topics?: TopicDefinition[]): Promise<void>;
  listTopics(): Promise<string[]>;
  /**
   * Removes the consumer groups of `sweep.topic` that an earlier build left
   * and no process reads any more. A broker that expires such groups itself
   * (Kafka) removes nothing here.
   */
  removeIdleGroups(sweep: IdleGroupSweep): Promise<IdleGroupSweepResult>;
}
