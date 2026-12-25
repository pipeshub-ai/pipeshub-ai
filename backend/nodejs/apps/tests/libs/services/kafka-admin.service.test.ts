import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Kafka } from 'kafkajs';
import {
  KafkaAdminService,
  REQUIRED_KAFKA_TOPICS,
  REQUIRED_TOPICS,
  buildRequiredTopics,
  ensureKafkaTopicsExist,
} from '../../../src/libs/services/kafka-admin.service';
import { createMockLogger } from '../../helpers/mock-logger';

describe('KafkaAdminService', () => {
  let mockAdmin: any;
  let mockLogger: any;
  let kafkaStub: sinon.SinonStub;

  beforeEach(() => {
    mockLogger = createMockLogger();
    mockAdmin = {
      connect: sinon.stub().resolves(),
      disconnect: sinon.stub().resolves(),
      listTopics: sinon.stub().resolves([]),
      createTopics: sinon.stub().resolves(true),
      fetchTopicMetadata: sinon.stub().resolves({ topics: [] }),
    };
    kafkaStub = sinon.stub(Kafka.prototype, 'admin').returns(mockAdmin);
  });

  afterEach(() => {
    sinon.restore();
  });

  describe('REQUIRED_KAFKA_TOPICS', () => {
    it('should have expected topics', () => {
      expect(REQUIRED_KAFKA_TOPICS).to.be.an('array');
      const topicNames = REQUIRED_KAFKA_TOPICS.map((t) => t.topic);
      expect(topicNames).to.include('record-events');
      expect(topicNames).to.include('record-events-priority');
      expect(topicNames).to.include('code-graph-events');
      expect(topicNames).to.include('entity-events');
      expect(topicNames).to.include('ai-config-events');
      expect(topicNames).to.include('sync-events');
      expect(topicNames).to.include('health-check');
    });

    it('creates the memory projector wake-up topic Python consumes (Topic.MEMORY_INDEX_EVENTS)', () => {
      const topicNames = REQUIRED_KAFKA_TOPICS.map((t) => t.topic);
      expect(topicNames).to.include('memory-index-events');
    });

    it('should have partition and replication config', () => {
      for (const topic of REQUIRED_KAFKA_TOPICS) {
        expect(topic.numPartitions).to.equal(
          topic.topic === 'record-events' ||
            topic.topic === 'record-events-priority' ||
            topic.topic === 'record-title-events'
            ? 32
            : 1,
        );
        expect(topic.replicationFactor).to.equal(1);
      }
    });

    it('should never grow an existing topic by the new-install default alone', () => {
      // KAFKA_TOPIC_PARTITIONS is unset in the test environment.
      for (const topic of REQUIRED_KAFKA_TOPICS) {
        expect(topic.growExisting).to.equal(false);
      }
    });
  });

  describe('KAFKA_TOPIC_PARTITIONS', () => {
    const name = 'KAFKA_TOPIC_PARTITIONS';
    let saved: string | undefined;
    beforeEach(() => {
      saved = process.env[name];
      sinon.stub(console, 'warn');
    });
    afterEach(() => {
      if (saved === undefined) delete process.env[name];
      else process.env[name] = saved;
    });

    const recordEvents = () =>
      buildRequiredTopics().find((t) => t.topic === 'record-events')!;

    it('grows existing topics only for a positive whole number', () => {
      process.env[name] = '8';
      expect(recordEvents()).to.include({ numPartitions: 8, growExisting: true });
      process.env[name] = ' 16 ';
      expect(recordEvents()).to.include({ numPartitions: 16, growExisting: true });
    });

    for (const value of [undefined, '', '   ', '0', '-4', '4x', '1.5', '99999999999999999999']) {
      it(`treats ${JSON.stringify(value)} as not set: 32 for a new topic, no growth`, () => {
        if (value === undefined) delete process.env[name];
        else process.env[name] = value;
        expect(recordEvents()).to.include({ numPartitions: 32, growExisting: false });
      });
    }
  });

  describe('partition growth of existing topics', () => {
    beforeEach(() => {
      mockAdmin.createPartitions = sinon.stub().resolves(true);
      mockAdmin.listTopics.resolves(['record-events']);
      mockAdmin.fetchTopicMetadata.resolves({
        topics: [{ name: 'record-events', partitions: [{ partitionId: 0 }] }],
      });
    });

    it('leaves an existing one-partition topic alone without an explicit setting', async () => {
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
      await service.ensureTopicsExist([{ topic: 'record-events', numPartitions: 32 }]);
      expect(mockAdmin.fetchTopicMetadata.called).to.be.false;
      expect(mockAdmin.createPartitions.called).to.be.false;
      expect(mockAdmin.createTopics.called).to.be.false;
    });

    it('grows an existing topic when the partition count was set explicitly', async () => {
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
      await service.ensureTopicsExist([
        { topic: 'record-events', numPartitions: 8, growExisting: true },
      ]);
      expect(mockAdmin.createPartitions.calledOnce).to.be.true;
      expect(mockAdmin.createPartitions.firstCall.args[0].topicPartitions).to.deep.equal([
        { topic: 'record-events', count: 8 },
      ]);
    });

    it('creates a new indexing topic with 32 partitions by default', async () => {
      mockAdmin.listTopics.resolves([]);
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
      await service.ensureTopicsExist();
      const created = mockAdmin.createTopics.firstCall.args[0].topics;
      const recordEvents = created.find((t: { topic: string }) => t.topic === 'record-events');
      expect(recordEvents.numPartitions).to.equal(32);
      const priority = created.find((t: { topic: string }) => t.topic === 'record-events-priority');
      expect(priority.numPartitions).to.equal(32);
      expect(mockAdmin.createPartitions.called).to.be.false;
    });
  });

  describe('constructor', () => {
    it('should create an instance with config', () => {
      const config = { brokers: ['localhost:9092'], clientId: 'test' };
      const service = new KafkaAdminService(config, mockLogger);
      expect(service).to.be.instanceOf(KafkaAdminService);
    });

    it('should default clientId to pipeshub-admin', () => {
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      expect(service).to.exist;
    });
  });

  describe('ensureTopicsExist', () => {
    it('should create missing topics', async () => {
      mockAdmin.listTopics.resolves(['existing-topic']);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      await service.ensureTopicsExist(REQUIRED_KAFKA_TOPICS);
      expect(mockAdmin.connect.calledOnce).to.be.true;
      expect(mockAdmin.createTopics.calledOnce).to.be.true;
      expect(mockAdmin.disconnect.calledOnce).to.be.true;
    });

    it('should skip creation when all topics exist', async () => {
      mockAdmin.listTopics.resolves(REQUIRED_KAFKA_TOPICS.map((t) => t.topic));
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      await service.ensureTopicsExist(REQUIRED_KAFKA_TOPICS);
      expect(mockAdmin.createTopics.called).to.be.false;
    });

    it('should handle TOPIC_ALREADY_EXISTS error', async () => {
      const error: any = new Error('topic exists');
      error.type = 'TOPIC_ALREADY_EXISTS';
      mockAdmin.listTopics.rejects(error);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      // Should not throw
      await service.ensureTopicsExist();
    });

    it('should rethrow non-TOPIC_ALREADY_EXISTS errors', async () => {
      mockAdmin.listTopics.rejects(new Error('broker unavailable'));
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      try {
        await service.ensureTopicsExist();
        expect.fail('Should have thrown');
      } catch (error: any) {
        expect(error.message).to.equal('broker unavailable');
      }
    });

    it('should handle createTopics returning false', async () => {
      mockAdmin.listTopics.resolves([]);
      mockAdmin.createTopics.resolves(false);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      await service.ensureTopicsExist(REQUIRED_KAFKA_TOPICS);
      expect(mockLogger.info.called).to.be.true;
    });

    it('should disconnect even on error', async () => {
      mockAdmin.listTopics.rejects(new Error('fail'));
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      try {
        await service.ensureTopicsExist();
      } catch (_e) {
        /* expected */
      }
      expect(mockAdmin.disconnect.calledOnce).to.be.true;
    });

    it('should handle disconnect error gracefully', async () => {
      mockAdmin.listTopics.resolves(REQUIRED_KAFKA_TOPICS.map((t) => t.topic));
      mockAdmin.disconnect.rejects(new Error('disconnect failed'));
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      // Should not throw even though disconnect fails
      await service.ensureTopicsExist();
      expect(mockLogger.warn.called).to.be.true;
    });

    it('should use default topics when none provided', async () => {
      mockAdmin.listTopics.resolves([]);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      await service.ensureTopicsExist();
      expect(mockAdmin.createTopics.calledOnce).to.be.true;
      const createCall = mockAdmin.createTopics.firstCall.args[0];
      expect(createCall.topics).to.have.lengthOf(REQUIRED_KAFKA_TOPICS.length);
    });

    it('should use default numPartitions and replicationFactor when not provided', async () => {
      mockAdmin.listTopics.resolves([]);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      const topicsWithoutDefaults = [
        { topic: 'no-defaults-1' },
        { topic: 'no-defaults-2' },
      ];
      await service.ensureTopicsExist(topicsWithoutDefaults);
      const createCall = mockAdmin.createTopics.firstCall.args[0];
      expect(createCall.topics[0].numPartitions).to.equal(1);
      expect(createCall.topics[0].replicationFactor).to.equal(1);
      expect(createCall.topics[1].numPartitions).to.equal(1);
      expect(createCall.topics[1].replicationFactor).to.equal(1);
    });

    it("creates topics that carry the broker's own time on each message", async () => {
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
      await service.ensureTopicsExist();
      expect(mockAdmin.createTopics.calledOnce).to.be.true;
      const { topics } = mockAdmin.createTopics.firstCall.args[0];
      expect(topics).to.have.lengthOf(REQUIRED_KAFKA_TOPICS.length);
      for (const topic of topics) {
        expect(topic.configEntries, topic.topic).to.deep.equal([
          { name: 'message.timestamp.type', value: 'LogAppendTime' },
        ]);
      }
    });

    for (const type of ['INVALID_CONFIG', 'POLICY_VIOLATION']) {
      it(`creates the topics without that setting where the broker answers ${type}`, async () => {
        const refused = Object.assign(new Error('Topic creation errors'), {
          errors: [Object.assign(new Error('refused'), { type, topic: 'record-events' })],
        });
        mockAdmin.createTopics.onFirstCall().rejects(refused);
        mockAdmin.createTopics.onSecondCall().resolves(true);
        const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
        await service.ensureTopicsExist([{ topic: 'record-events', numPartitions: 4 }]);
        expect(mockAdmin.createTopics.calledTwice).to.be.true;
        expect(mockAdmin.createTopics.secondCall.args[0].topics).to.deep.equal([
          { topic: 'record-events', numPartitions: 4, replicationFactor: 1 },
        ]);
        expect(mockLogger.warn.calledOnce).to.be.true;
      });
    }

    it('does not try again without the setting after any other error', async () => {
      mockAdmin.createTopics.rejects(
        Object.assign(new Error('too few brokers'), { type: 'INVALID_REPLICATION_FACTOR' }),
      );
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] }, mockLogger);
      try {
        await service.ensureTopicsExist([{ topic: 'record-events' }]);
        expect.fail('Should have thrown');
      } catch (error: any) {
        expect(error.message).to.equal('too few brokers');
      }
      expect(mockAdmin.createTopics.calledOnce).to.be.true;
    });

    it('should use explicit numPartitions and replicationFactor when provided', async () => {
      mockAdmin.listTopics.resolves([]);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      const topics = [
        { topic: 'custom-partitions', numPartitions: 3, replicationFactor: 2 },
      ];
      await service.ensureTopicsExist(topics);
      const createCall = mockAdmin.createTopics.firstCall.args[0];
      expect(createCall.topics[0].numPartitions).to.equal(3);
      expect(createCall.topics[0].replicationFactor).to.equal(2);
    });
  });

  describe('listTopics', () => {
    it('should return list of topics', async () => {
      mockAdmin.listTopics.resolves(['topic1', 'topic2']);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      const topics = await service.listTopics();
      expect(topics).to.deep.equal(['topic1', 'topic2']);
      expect(mockAdmin.connect.calledOnce).to.be.true;
      expect(mockAdmin.disconnect.calledOnce).to.be.true;
    });
  });

  describe('removeIdleGroups', () => {
    it('OPS1-4-8: removes nothing and asks the broker nothing (Kafka expires an empty group itself)', async () => {
      const service = new KafkaAdminService({ brokers: ['localhost:9092'] } as never, mockLogger);
      expect(await service.removeIdleGroups()).to.deep.equal({ removed: [], left: [] });
      expect(mockAdmin.connect.called).to.be.false;
    });
  });

  describe('describeTopics', () => {
    it('should return topic metadata', async () => {
      const mockMetadata = { topics: [{ name: 'test', partitions: [] }] };
      mockAdmin.fetchTopicMetadata.resolves(mockMetadata);
      const config = { brokers: ['localhost:9092'] };
      const service = new KafkaAdminService(config, mockLogger);
      const result = await service.describeTopics(['test']);
      expect(result).to.deep.equal(mockMetadata);
    });
  });

  describe('ensureKafkaTopicsExist (utility function)', () => {
    it('should create admin service and ensure topics', async () => {
      mockAdmin.listTopics.resolves([]);
      const kafkaConfig = { brokers: ['localhost:9092'] };
      await ensureKafkaTopicsExist(kafkaConfig, mockLogger);
      expect(mockAdmin.connect.calledOnce).to.be.true;
    });

    it('should pass custom topics', async () => {
      mockAdmin.listTopics.resolves([]);
      const kafkaConfig = { brokers: ['localhost:9092'] };
      const customTopics = [
        { topic: 'custom-topic', numPartitions: 3, replicationFactor: 2 },
      ];
      await ensureKafkaTopicsExist(kafkaConfig, mockLogger, customTopics);
      const createCall = mockAdmin.createTopics.firstCall.args[0];
      expect(createCall.topics[0]!.topic).to.equal('custom-topic');
    });

    it('should pass ssl and sasl config', async () => {
      mockAdmin.listTopics.resolves(REQUIRED_KAFKA_TOPICS.map((t) => t.topic));
      const kafkaConfig = {
        brokers: ['localhost:9092'],
        ssl: true,
        sasl: {
          mechanism: 'plain' as const,
          username: 'user',
          password: 'pass',
        },
      };
      await ensureKafkaTopicsExist(kafkaConfig, mockLogger);
      // Should complete without error
    });
  });

});
