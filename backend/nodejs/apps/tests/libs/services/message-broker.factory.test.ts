import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createMockLogger, MockLogger } from '../../helpers/mock-logger';
import { KafkaConfig } from '../../../src/libs/types/kafka.types';
import { RedisBrokerConfig } from '../../../src/libs/types/messaging.types';
import { ENV_MESSAGE_BROKER } from '../../../src/libs/constants/messaging.constants';
import { stubGetRedisProvider, createFakeRedisProvider } from '../../helpers/fake-redis-provider';

import {
  getMessageBrokerType,
  createMessageProducerForBrokerType,
  createMessageConsumerForBrokerType,
  createMessageAdminForBrokerType,
  buildRedisBrokerConfig,
  ensureMessageTopicsExist,
  ensureMessageTopicsExistFromConfig,
  resolveMessageBrokerConfig,
  createMessageProducer,
  createMessageConsumer,
  createBroadcastMessageConsumer,
  createMessageAdmin,
  createMessageProducerFromConfig,
  createMailMessageConsumer,
  createDedicatedMessageConsumer,
  REQUIRED_TOPICS,
} from '../../../src/libs/services/message-broker.factory';
import { Kafka } from 'kafkajs';
import { MAIL_MESSAGE_BUDGET_MS } from '../../../src/modules/mail/types/mail-event.types';

import {
  BaseKafkaProducerConnection,
  BaseKafkaConsumerConnection,
} from '../../../src/libs/services/kafka.service';
import {
  BasePgQueueProducerConnection,
  BasePgQueueConsumerConnection,
  PgQueueAdminService,
} from '../../../src/libs/services/pg-queue.service';
import { KafkaAdminService } from '../../../src/libs/services/kafka-admin.service';
import {
  BaseRedisStreamsProducerConnection,
  BaseRedisStreamsConsumerConnection,
  RedisStreamsAdminService,
  RedisStreamsBroadcastConsumer,
} from '../../../src/libs/services/redis-streams.service';

describe('MessageBrokerFactory', () => {
  let mockLogger: MockLogger;

  const kafkaConfig: KafkaConfig = {
    type: 'kafka',
    clientId: 'test-client',
    brokers: ['localhost:9092'],
    groupId: 'test-group',
  };

  const redisConfig: RedisBrokerConfig = {
    type: 'redis',
    host: 'localhost',
    port: 6379,
    password: undefined,
    db: 0,
    maxLen: 10000,
    clientId: 'test-client',
    groupId: 'test-group',
  };

  beforeEach(() => {
    mockLogger = createMockLogger();
    // Redis-path factories build real `BaseRedisStreamsProducerConnection` /
    // `...ConsumerConnection` / `RedisStreamsAdminService` instances, which
    // resolve their client through `getRedisProvider()` -- stub the
    // provider (R18), not the `ioredis` module it would otherwise
    // construct a real client from.
    stubGetRedisProvider(createFakeRedisProvider());
  });

  afterEach(() => {
    sinon.restore();
    delete process.env.MESSAGE_BROKER;
    delete process.env.REDIS_STREAMS_MAXLEN;
    delete process.env.REDIS_STREAMS_RETENTION_MODE;
  });

  describe('createMailMessageConsumer', () => {
    const appConfig = {
      kafka: { brokers: ['localhost:9092'] },
      redis: { host: 'localhost', port: 6379 },
    } as any;

    it('gives the kafka mail group a session long enough for one message budget', () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const consumerSpy = sinon.spy(Kafka.prototype, 'consumer');

      createMailMessageConsumer(appConfig, mockLogger as any);

      const opts = consumerSpy.firstCall.args[0];
      expect(opts.groupId).to.equal('mail-consumer-group');
      expect(opts.sessionTimeout).to.be.greaterThan(MAIL_MESSAGE_BUDGET_MS);
      expect(opts.rebalanceTimeout).to.be.greaterThan(MAIL_MESSAGE_BUDGET_MS);
    });

    it('keeps a redis mail job from being reclaimed while it is still running', () => {
      process.env.MESSAGE_BROKER = 'redis';

      const consumer = createMailMessageConsumer(appConfig, mockLogger as any);

      expect((consumer as any).config.claimMinIdleMs).to.be.greaterThan(
        MAIL_MESSAGE_BUDGET_MS,
      );
    });

    it('takes one redis mail job at a time so queued jobs do not idle into a reclaim', () => {
      process.env.MESSAGE_BROKER = 'redis';

      const consumer = createMailMessageConsumer(appConfig, mockLogger as any);

      expect((consumer as any).count).to.equal(1);
    });
  });

  // ================================================================
  // getMessageBrokerType
  // ================================================================
  describe('getMessageBrokerType', () => {
    it('should default to redis when env var is not set', () => {
      delete process.env.MESSAGE_BROKER;
      expect(getMessageBrokerType()).to.equal('redis');
    });

    it('should return kafka when env is kafka', () => {
      process.env.MESSAGE_BROKER = 'kafka';
      expect(getMessageBrokerType()).to.equal('kafka');
    });

    it('should return redis when env is redis', () => {
      process.env.MESSAGE_BROKER = 'redis';
      expect(getMessageBrokerType()).to.equal('redis');
    });

    it('should return postgres when env is postgres', () => {
      process.env.MESSAGE_BROKER = 'postgres';
      expect(getMessageBrokerType()).to.equal('postgres');
    });

    it('should be case-insensitive', () => {
      process.env.MESSAGE_BROKER = 'KAFKA';
      expect(getMessageBrokerType()).to.equal('kafka');

      process.env.MESSAGE_BROKER = 'Redis';
      expect(getMessageBrokerType()).to.equal('redis');
    });

    it('should throw for unsupported broker types', () => {
      process.env.MESSAGE_BROKER = 'rabbitmq';
      expect(() => getMessageBrokerType()).to.throw(
        `Unsupported ${ENV_MESSAGE_BROKER} type`,
      );
    });
  });

  // ================================================================
  // REDIS_KEY_NAMESPACE guard
  // ================================================================
  describe('buildRedisBrokerConfig REDIS_KEY_NAMESPACE guard', () => {
    afterEach(() => {
      delete process.env.REDIS_KEY_NAMESPACE;
    });

    it('refuses a namespaced Redis Streams broker', () => {
      // The namespace isolates KV keys, the invalidation channel and the
      // BullMQ prefix -- but not stream or consumer-group names. Two releases
      // on one endpoint would share both, so a message produced by one can be
      // delivered to the other's consumer and acked there.
      process.env.REDIS_KEY_NAMESPACE = 'tenant-a';
      expect(() => buildRedisBrokerConfig(redisConfig)).to.throw(
        /does not isolate Redis Streams/,
      );
    });

    it('allows an unset or blank namespace', () => {
      delete process.env.REDIS_KEY_NAMESPACE;
      expect(() => buildRedisBrokerConfig(redisConfig)).to.not.throw();
      process.env.REDIS_KEY_NAMESPACE = '   ';
      expect(() => buildRedisBrokerConfig(redisConfig)).to.not.throw();
    });
  });

  // ================================================================
  // createMessageProducerForBrokerType
  // ================================================================
  describe('createMessageProducerForBrokerType', () => {
    it('should return a Kafka producer when broker type is kafka', () => {
      const producer = createMessageProducerForBrokerType(
        'kafka',
        kafkaConfig,
        undefined,
        mockLogger as any,
      );
      expect(producer).to.be.instanceOf(BaseKafkaProducerConnection);
    });

    it('should return a Redis producer when broker type is redis', () => {
      const producer = createMessageProducerForBrokerType(
        'redis',
        undefined,
        redisConfig,
        mockLogger as any,
      );
      expect(producer).to.be.instanceOf(BaseRedisStreamsProducerConnection);
    });

    it('should throw when kafka config is missing for kafka broker', () => {
      expect(() =>
        createMessageProducerForBrokerType(
          'kafka',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Kafka config is required');
    });

    it('should throw when redis config is missing for redis broker', () => {
      expect(() =>
        createMessageProducerForBrokerType(
          'redis',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Redis config is required');
    });
  });

  // ================================================================
  // createMessageConsumerForBrokerType
  // ================================================================
  describe('createMessageConsumerForBrokerType', () => {
    it('should return a Kafka consumer when broker type is kafka', () => {
      const consumer = createMessageConsumerForBrokerType(
        'kafka',
        kafkaConfig,
        undefined,
        mockLogger as any,
      );
      expect(consumer).to.be.instanceOf(BaseKafkaConsumerConnection);
    });

    it('should return a Redis consumer when broker type is redis', () => {
      const consumer = createMessageConsumerForBrokerType(
        'redis',
        undefined,
        redisConfig,
        mockLogger as any,
      );
      expect(consumer).to.be.instanceOf(BaseRedisStreamsConsumerConnection);
    });

    it('should throw when kafka config is missing for kafka broker', () => {
      expect(() =>
        createMessageConsumerForBrokerType(
          'kafka',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Kafka config is required');
    });

    it('should throw when redis config is missing for redis broker', () => {
      expect(() =>
        createMessageConsumerForBrokerType(
          'redis',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Redis config is required');
    });
  });

  // ================================================================
  // createMessageAdminForBrokerType
  // ================================================================
  describe('createMessageAdminForBrokerType', () => {
    it('should return a KafkaAdminService when broker type is kafka', () => {
      const admin = createMessageAdminForBrokerType(
        'kafka',
        kafkaConfig,
        undefined,
        mockLogger as any,
      );
      expect(admin).to.be.instanceOf(KafkaAdminService);
    });

    it('should return a RedisStreamsAdminService when broker type is redis', () => {
      const admin = createMessageAdminForBrokerType(
        'redis',
        undefined,
        redisConfig,
        mockLogger as any,
      );
      expect(admin).to.be.instanceOf(RedisStreamsAdminService);
    });

    it('should throw when kafka config is missing for kafka broker', () => {
      expect(() =>
        createMessageAdminForBrokerType(
          'kafka',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Kafka config is required');
    });

    it('should throw when redis config is missing for redis broker', () => {
      expect(() =>
        createMessageAdminForBrokerType(
          'redis',
          undefined,
          undefined,
          mockLogger as any,
        ),
      ).to.throw('Redis config is required');
    });
  });

  // ================================================================
  // buildRedisBrokerConfig
  // ================================================================
  describe('buildRedisBrokerConfig', () => {
    it('should build config from redis connection params', () => {
      const config = buildRedisBrokerConfig(
        { host: 'redis.local', port: 6380, password: 'secret', db: 2 },
        { clientId: 'my-client', groupId: 'my-group' },
      );
      expect(config.type).to.equal('redis');
      expect(config.host).to.equal('redis.local');
      expect(config.port).to.equal(6380);
      expect(config.password).to.equal('secret');
      expect(config.db).to.equal(2);
      expect(config.clientId).to.equal('my-client');
      expect(config.groupId).to.equal('my-group');
    });

    it('should use REDIS_STREAMS_MAXLEN for maxLen only in maxlen retention mode', () => {
      process.env.REDIS_STREAMS_MAXLEN = '5000';
      process.env.REDIS_STREAMS_RETENTION_MODE = 'maxlen';
      const config = buildRedisBrokerConfig({ host: 'localhost', port: 6379 });
      expect(config.maxLen).to.equal(5000);
    });

    it('should default maxLen to 500000 in maxlen retention mode', () => {
      delete process.env.REDIS_STREAMS_MAXLEN;
      process.env.REDIS_STREAMS_RETENTION_MODE = 'maxlen';
      const config = buildRedisBrokerConfig({ host: 'localhost', port: 6379 });
      expect(config.maxLen).to.equal(500000);
    });

    it('should fail fast on an invalid REDIS_STREAMS_RETENTION_MODE', () => {
      process.env.REDIS_STREAMS_RETENTION_MODE = 'bogus';
      expect(() => buildRedisBrokerConfig({ host: 'localhost', port: 6379 })).to.throw(
        /REDIS_STREAMS_RETENTION_MODE must be "after_ack" or "maxlen"/,
      );
    });

    it('should not cap streams by default, even when REDIS_STREAMS_MAXLEN is set', () => {
      process.env.REDIS_STREAMS_MAXLEN = '500000';
      delete process.env.REDIS_STREAMS_RETENTION_MODE;
      const config = buildRedisBrokerConfig({ host: 'localhost', port: 6379 });
      expect(config.maxLen).to.be.undefined;
    });

  });

  // ================================================================
  // REQUIRED_TOPICS
  // ================================================================
  describe('REQUIRED_TOPICS', () => {
    it('should export the required topics from kafka-admin.service', () => {
      expect(REQUIRED_TOPICS).to.be.an('array');
      const topicNames = REQUIRED_TOPICS.map((t: any) => t.topic);
      expect(topicNames).to.include('record-events');
      expect(topicNames).to.include('record-title-events');
      expect(topicNames).to.include('entity-events');
      expect(topicNames).to.include('ai-config-events');
      expect(topicNames).to.include('sync-events');
      expect(topicNames).to.include('health-check');
    });
  });

  // ================================================================
  // ensureMessageTopicsExist
  // ================================================================
  describe('ensureMessageTopicsExist', () => {
    it('should create admin and call ensureTopicsExist for kafka', async () => {
      const ensureStub = sinon
        .stub(KafkaAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      await ensureMessageTopicsExist(
        {
          type: 'kafka',
          kafka: { type: 'kafka', brokers: ['localhost:9092'] },
        },
        mockLogger as any,
      );
      expect(ensureStub.calledOnce).to.be.true;
    });

    it('should create admin and call ensureTopicsExist for redis', async () => {
      const ensureStub = sinon
        .stub(RedisStreamsAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      await ensureMessageTopicsExist(
        { type: 'redis', redis: redisConfig },
        mockLogger as any,
      );
      expect(ensureStub.calledOnce).to.be.true;
    });

    it('should pass custom topics when provided', async () => {
      const ensureStub = sinon
        .stub(KafkaAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      const customTopics = [
        { topic: 'custom-topic', numPartitions: 3, replicationFactor: 2 },
      ];
      await ensureMessageTopicsExist(
        {
          type: 'kafka',
          kafka: { type: 'kafka', brokers: ['localhost:9092'] },
        },
        mockLogger as any,
        customTopics,
      );
      expect(ensureStub.firstCall.args[0]).to.deep.equal(customTopics);
    });
  });

  // ================================================================
  // resolveMessageBrokerConfig
  // ================================================================
  describe('PostgreSQL broker', () => {
    it('resolves without any Redis or Kafka settings and builds the queue classes', () => {
      process.env.MESSAGE_BROKER = 'postgres';
      const r = resolveMessageBrokerConfig({ kafka: { brokers: [] }, redis: { host: '', port: 0 } } as any);
      expect(r).to.deep.equal({ type: 'postgres' });
      expect(createMessageProducer(r, mockLogger as any)).to.be.instanceOf(BasePgQueueProducerConnection);
      expect(createMessageConsumer(r, mockLogger as any)).to.be.instanceOf(BasePgQueueConsumerConnection);
      expect(createMessageAdminForBrokerType('postgres' as any, undefined, undefined, mockLogger as any)).to.be.instanceOf(PgQueueAdminService);
    });

    it('fails connect() when the queue cannot be reached, like the Kafka and Redis connections', async () => {
      process.env.MESSAGE_BROKER = 'postgres';
      for (const make of [createMessageProducer, createMessageConsumer]) {
        const c = make({ type: 'postgres' } as any, mockLogger as any) as any;
        c.healthCheck = async () => false;
        let err: unknown;
        await c.connect().catch((e: unknown) => { err = e; });
        expect(err, make.name).to.be.instanceOf(Error);
        expect(c.isConnected()).to.equal(false);
        c.healthCheck = async () => true;
        await c.connect();
        expect(c.isConnected()).to.equal(true);
      }
    });

    it('a dedicated consumer keeps the group it has always had on PostgreSQL unless its caller asks for its own', () => {
      process.env.MESSAGE_BROKER = 'postgres';
      const app = { kafka: { brokers: [] }, redis: { host: '', port: 0 } } as any;
      // Existing callers (connector triggers): an install's pending deliveries are in this group.
      const legacy = createDedicatedMessageConsumer(app, mockLogger as any, 'agent-harness-triggers', 'agent-harness-triggers') as any;
      expect(legacy.groupId).to.equal('notification-consumer-group');
      const own = createDedicatedMessageConsumer(app, mockLogger as any, 'parts-1', 'memory-part-registry', { postgresOwnGroup: true }) as any;
      expect(own.groupId).to.equal('memory-part-registry');
    });

    it('gives the mail consumer its own group and a claim that outlives one send', () => {
      process.env.MESSAGE_BROKER = 'postgres';
      const c = createMailMessageConsumer({ kafka: { brokers: [] }, redis: { host: '', port: 0 } } as any, mockLogger as any);
      expect(c).to.be.instanceOf(BasePgQueueConsumerConnection);
      expect((c as any).groupId).to.equal('mail-consumer-group');
      expect((c as any).config.claimMinIdleMs).to.be.greaterThan(MAIL_MESSAGE_BUDGET_MS);
      expect((c as any).config.readCount).to.equal(1);
    });
  });

  describe('resolveMessageBrokerConfig', () => {
    it('should resolve kafka when MESSAGE_BROKER=kafka', () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const r = resolveMessageBrokerConfig({
        kafka: { brokers: ['localhost:9092'] },
        redis: { host: 'localhost', port: 6379 },
      } as any);
      expect(r.type).to.equal('kafka');
      expect((r as any).kafka.brokers).to.deep.equal(['localhost:9092']);
    });

    it('should resolve redis when MESSAGE_BROKER=redis', () => {
      process.env.MESSAGE_BROKER = 'redis';
      const r = resolveMessageBrokerConfig({
        kafka: { brokers: ['localhost:9092'] },
        redis: { host: 'localhost', port: 6379 },
      } as any);
      expect(r.type).to.equal('redis');
      expect((r as any).redis.host).to.equal('localhost');
    });

    it('should throw when kafka brokers array is empty', () => {
      process.env.MESSAGE_BROKER = 'kafka';
      expect(() =>
        resolveMessageBrokerConfig({
          kafka: { brokers: [] },
          redis: { host: 'localhost', port: 6379 },
        } as any),
      ).to.throw('Kafka brokers');
    });

    it('should throw when redis host is empty string', () => {
      process.env.MESSAGE_BROKER = 'redis';
      expect(() =>
        resolveMessageBrokerConfig({
          kafka: { brokers: ['localhost:9092'] },
          redis: { host: '', port: 6379 },
        } as any),
      ).to.throw('Redis host');
    });
  });

  // ================================================================
  // createMessageProducer (high-level, takes ResolvedMessageBrokerConfig)
  // ================================================================
  describe('createMessageProducer', () => {
    it('should create a Kafka producer from resolved kafka config', () => {
      const resolved = { type: 'kafka' as const, kafka: kafkaConfig };
      const producer = createMessageProducer(resolved, mockLogger as any);
      expect(producer).to.be.instanceOf(BaseKafkaProducerConnection);
    });

    it('should create a Redis producer from resolved redis config', () => {
      const resolved = { type: 'redis' as const, redis: redisConfig };
      const producer = createMessageProducer(resolved, mockLogger as any);
      expect(producer).to.be.instanceOf(BaseRedisStreamsProducerConnection);
    });
  });

  describe('createBroadcastMessageConsumer (OPS1-4-12)', () => {
    it('kafka: a consumer in a group of its own, named by the identity', () => {
      const consumerSpy = sinon.spy(Kafka.prototype, 'consumer');

      const consumer = createBroadcastMessageConsumer(
        { type: 'kafka', kafka: kafkaConfig } as never,
        mockLogger as any,
        'cp-events-pod-1',
      );

      expect(consumer).to.be.instanceOf(BaseKafkaConsumerConnection);
      expect(consumerSpy.firstCall.args[0].groupId).to.equal('cp-events-pod-1');
    });

    it('redis: the subscriber that holds no consumer group', () => {
      const consumer = createBroadcastMessageConsumer(
        { type: 'redis', redis: redisConfig } as never,
        mockLogger as any,
        'cp-events-pod-1',
      );

      expect(consumer).to.be.instanceOf(RedisStreamsBroadcastConsumer);
    });
  });

  describe('createMessageAdmin', () => {
    it('gives the admin of the resolved broker', () => {
      expect(
        createMessageAdmin({ type: 'kafka', kafka: kafkaConfig } as never, mockLogger as any),
      ).to.be.instanceOf(KafkaAdminService);
      expect(
        createMessageAdmin({ type: 'redis', redis: redisConfig } as never, mockLogger as any),
      ).to.be.instanceOf(RedisStreamsAdminService);
    });
  });

  // ================================================================
  // createMessageConsumer (high-level, takes ResolvedMessageBrokerConfig)
  // ================================================================
  describe('createMessageConsumer', () => {
    it('should create a Kafka consumer from resolved kafka config', () => {
      const resolved = { type: 'kafka' as const, kafka: kafkaConfig };
      const consumer = createMessageConsumer(resolved, mockLogger as any);
      expect(consumer).to.be.instanceOf(BaseKafkaConsumerConnection);
    });

    it('should create a Redis consumer from resolved redis config', () => {
      const resolved = { type: 'redis' as const, redis: redisConfig };
      const consumer = createMessageConsumer(resolved, mockLogger as any);
      expect(consumer).to.be.instanceOf(BaseRedisStreamsConsumerConnection);
    });
  });

  // ================================================================
  // createMessageProducerFromConfig
  // ================================================================
  describe('createMessageProducerFromConfig', () => {
    it('should create a kafka producer from AppConfig', () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const appConfig = {
        kafka: {
          clientId: 'app',
          brokers: ['localhost:9092'],
          groupId: 'app-group',
        },
        redis: { host: 'localhost', port: 6379 },
      } as any;
      const producer = createMessageProducerFromConfig(
        appConfig,
        mockLogger as any,
      );
      expect(producer).to.be.instanceOf(BaseKafkaProducerConnection);
    });

    it('should create a redis producer from AppConfig', () => {
      process.env.MESSAGE_BROKER = 'redis';
      const appConfig = {
        kafka: { brokers: ['localhost:9092'] },
        redis: { host: 'localhost', port: 6379 },
      } as any;
      const producer = createMessageProducerFromConfig(
        appConfig,
        mockLogger as any,
      );
      expect(producer).to.be.instanceOf(BaseRedisStreamsProducerConnection);
    });
  });

  // ================================================================
  // ensureMessageTopicsExistFromConfig
  // ================================================================
  describe('ensureMessageTopicsExistFromConfig', () => {
    it('should ensure topics for kafka via AppConfig', async () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const ensureStub = sinon
        .stub(KafkaAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      const appConfig = {
        kafka: {
          clientId: 'app',
          brokers: ['localhost:9092'],
          groupId: 'app-group',
        },
        redis: { host: 'localhost', port: 6379 },
      } as any;
      await ensureMessageTopicsExistFromConfig(appConfig, mockLogger as any);
      expect(ensureStub.calledOnce).to.be.true;
    });

    it('should ensure topics for redis via AppConfig', async () => {
      process.env.MESSAGE_BROKER = 'redis';
      const ensureStub = sinon
        .stub(RedisStreamsAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      const appConfig = {
        kafka: { brokers: ['localhost:9092'] },
        redis: { host: 'localhost', port: 6379 },
      } as any;
      await ensureMessageTopicsExistFromConfig(appConfig, mockLogger as any);
      expect(ensureStub.calledOnce).to.be.true;
    });

    it('should pass custom topics when provided', async () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const ensureStub = sinon
        .stub(KafkaAdminService.prototype, 'ensureTopicsExist')
        .resolves();
      const customTopics = [
        { topic: 'custom', numPartitions: 1, replicationFactor: 1 },
      ];
      await ensureMessageTopicsExistFromConfig(
        {
          kafka: { clientId: 'a', brokers: ['b:9092'], groupId: 'g' },
          redis: { host: 'localhost', port: 6379 },
        } as any,
        mockLogger as any,
        customTopics,
      );
      expect(ensureStub.firstCall.args[0]).to.deep.equal(customTopics);
    });
  });
});
