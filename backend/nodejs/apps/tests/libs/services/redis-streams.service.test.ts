import 'reflect-metadata';
import { configureEnvelope, configureInbox, deriveKey, sign } from '../../../src/libs/context/envelope';
import { MemInbox } from '../../helpers/memory-inbox';
import { currentOrgContext, makeOrgContext, orgContextStorage, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { expect } from 'chai';
import { deliveryHeartbeat } from '../../../src/libs/services/delivery-heartbeat';
import sinon from 'sinon';
import { EventEmitter } from 'events';
import { MessageBrokerError } from '../../../src/libs/errors/messaging.errors';
import { OutageLevel } from '../../../src/libs/utils/outage-level';
import { createMockLogger, MockLogger } from '../../helpers/mock-logger';
import { stubGetRedisProvider } from '../../helpers/fake-redis-provider';
import { IRedisConnectionProvider } from '../../../src/libs/services/redis/connectionProvider.interface';
import { RedisBrokerConfig, StreamMessage } from '../../../src/libs/types/messaging.types';
import { onPlatformEvent } from '../../../src/libs/platform-events';

// ---------------------------------------------------------------------------
// Mock Redis client, shared by every connection the module under test opens
// (producer.redis, consumer.redis, consumer.ackRedis, admin's client) --
// mirrors the pre-provider-refactor test setup where `new Redis(...)`
// always returned the same instance.
// ---------------------------------------------------------------------------
class MockRedisClient extends EventEmitter {
  status = 'ready';
  connect = sinon.stub().resolves();
  quit = sinon.stub().resolves();
  xadd = sinon.stub().resolves('1234567890-0');
  xreadgroup = sinon.stub().resolves(null);
  xack = sinon.stub().resolves(1);
  xclaim = sinon.stub().resolves([]);
  eval = sinon.stub().resolves(1);
  xgroup = sinon.stub().resolves();
  xautoclaim = sinon.stub().resolves(['0-0', [], []]);
  xpending = sinon.stub().resolves([]);
  ping = sinon.stub().resolves('PONG');
  exists = sinon.stub().resolves(0);
  scan = sinon.stub().resolves(['0', []]);
  keys = sinon.stub().resolves([]);
  type = sinon.stub().resolves('string');
  pipeline = sinon.stub();
}

/**
 * Stub `getRedisProvider` so every client the module under test asks for
 * (`createClient`/`getClient`) is `mockClient`, and `scanKeys` fans out
 * through `mockClient.scan` the same way `StandaloneRedisProvider` does --
 * so assertions on `mockRedis.scan.callCount` still hold.
 */
let currentProvider: any;

function setupIoredisMock(mockClient: MockRedisClient) {
  // Typed, not `as any`: two of these doubles silently omitted `keyNamespace`,
  // which an `as any` cast lets through as `undefined`.
  const provider: IRedisConnectionProvider = {
    isCluster: false,
    mode: 'standalone',
    keyNamespace: '',
    getClient: sinon.stub().returns(mockClient),
    createClient: sinon.stub().returns(mockClient),
    createPubSubClient: sinon.stub().returns(mockClient),
    prepare: sinon.stub().resolves(),
    release: sinon.stub(),
    keySlot: sinon.stub().returns(0),
    loadScript: sinon.stub().resolves('fakesha'),
    connectionUrl: sinon.stub().returns('redis://fake:6379/0'),
    ping: sinon.stub().resolves(true),
    close: sinon.stub().resolves(),
    scanKeys: sinon.stub().callsFake(async function* (
      pattern: string,
    ): AsyncIterable<string> {
      let cursor = '0';
      do {
        const [nextCursor, found] = await mockClient.scan(
          cursor,
          'MATCH',
          pattern,
          'COUNT',
          '100',
        );
        cursor = nextCursor;
        yield* found;
      } while (cursor !== '0');
    }),
  };

  // Restored by the global `sinon.restore()` in this suite's `afterEach`.
  stubGetRedisProvider(provider as any);
  currentProvider = provider;

  const svcPath = require.resolve('../../../src/libs/services/redis-streams.service');
  delete require.cache[svcPath];

  return require('../../../src/libs/services/redis-streams.service');
}

describe('Redis Streams Service', () => {
  const defaultConfig: RedisBrokerConfig = {
    type: 'redis',
    host: 'localhost',
    port: 6379,
    password: undefined,
    db: 0,
    maxLen: 5000,
    clientId: 'test-client',
    groupId: 'test-group',
  };

  let mockLogger: MockLogger;
  let mockRedis: MockRedisClient;
  let BaseRedisStreamsProducerConnection: any;
  let BaseRedisStreamsConsumerConnection: any;
  let RedisStreamsAdminService: any;

  beforeEach(() => {
    mockLogger = createMockLogger();
    mockRedis = new MockRedisClient();
    const mod = setupIoredisMock(mockRedis);
    BaseRedisStreamsProducerConnection = mod.BaseRedisStreamsProducerConnection;
    BaseRedisStreamsConsumerConnection = mod.BaseRedisStreamsConsumerConnection;
    RedisStreamsAdminService = mod.RedisStreamsAdminService;
  });

  afterEach(() => {
    sinon.restore();
  });

  // Retry/backoff strategy now lives entirely in the connection provider
  // (`tests/libs/services/redis/standaloneRedisProvider.test.ts` and
  // `clusterRedisProvider.test.ts`) -- every Redis-backed feature shares
  // one strategy instead of each owning its own `retryStrategy` closure.

  // ================================================================
  // BaseRedisStreamsProducerConnection
  // ================================================================
  describe('BaseRedisStreamsProducerConnection', () => {
    let producer: any;

    beforeEach(() => {
      class TestRedisProducer extends BaseRedisStreamsProducerConnection {
        constructor(config: RedisBrokerConfig, logger: any) {
          super(config, logger);
        }
      }
      producer = new TestRedisProducer(defaultConfig, mockLogger);
    });

    describe('constructor', () => {
      it('should set maxLen from config', () => {
        expect(producer.maxLen).to.equal(5000);
      });

      it('should not cap streams when maxLen is not specified', async () => {
        class TestP extends BaseRedisStreamsProducerConnection {
          constructor(config: RedisBrokerConfig, logger: any) { super(config, logger); }
        }
        const p = new TestP({ ...defaultConfig, maxLen: undefined }, mockLogger);
        expect(p.maxLen).to.be.undefined;
        (p as any).redis = mockRedis;
        (p as any).initialized = true;
        await p.publish('test-topic', { key: 'k', value: 'v' });
        const args = mockRedis.xadd.firstCall.args;
        expect(args).to.not.include('MAXLEN');
        expect(args[1]).to.equal('*');
      });

      it('should keep a small fixed cap on the consumer-less health-check stream', async () => {
        class TestP extends BaseRedisStreamsProducerConnection {
          constructor(config: RedisBrokerConfig, logger: any) { super(config, logger); }
        }
        const p = new TestP({ ...defaultConfig, maxLen: undefined }, mockLogger);
        (p as any).redis = mockRedis;
        (p as any).initialized = true;
        await p.publish('health-check', { key: 'k', value: 'v' });
        const args = mockRedis.xadd.firstCall.args;
        expect(args.slice(1, 4)).to.deep.equal(['MAXLEN', '~', '1000']);
      });

      it('should report isConnected false before connect', () => {
        expect(producer.isConnected()).to.be.false;
      });
    });

    describe('connect', () => {
      it('should connect and set initialized to true', async () => {
        await producer.connect();
        expect(mockRedis.connect.calledOnce).to.be.true;
        expect(producer.isConnected()).to.be.true;
        expect(mockLogger.info.calledWithMatch('Successfully connected Redis Streams producer')).to.be.true;
      });

      it('should not reconnect if already connected', async () => {
        await producer.connect();
        await producer.connect();
        expect(mockRedis.connect.calledOnce).to.be.true;
      });

      it('should throw MessageBrokerError on connection failure', async () => {
        mockRedis.connect.rejects(new Error('Connection refused'));
        try {
          await producer.connect();
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
          expect((error as Error).message).to.include('Failed to connect Redis Streams producer');
        }
        expect(producer.isConnected()).to.be.false;
      });
    });

    describe('disconnect', () => {
      it('should disconnect and set initialized to false', async () => {
        await producer.connect();
        await producer.disconnect();
        expect(mockRedis.quit.calledOnce).to.be.true;
        expect(producer.isConnected()).to.be.false;
        expect(mockLogger.info.calledWithMatch('Successfully disconnected Redis Streams producer')).to.be.true;
      });

      it('should do nothing when not connected', async () => {
        await producer.disconnect();
        expect(mockRedis.quit.called).to.be.false;
      });

      it('should handle disconnect errors gracefully', async () => {
        await producer.connect();
        mockRedis.quit.rejects(new Error('Disconnect failed'));
        await producer.disconnect();
        expect(mockLogger.error.calledOnce).to.be.true;
      });
    });

    describe('isConnected', () => {
      it('should return true when initialized and redis status is ready', async () => {
        await producer.connect();
        mockRedis.status = 'ready';
        expect(producer.isConnected()).to.be.true;
      });

      it('should return false when redis status is not ready', async () => {
        await producer.connect();
        mockRedis.status = 'connecting';
        expect(producer.isConnected()).to.be.false;
      });
    });

    describe('publish', () => {
      beforeEach(async () => {
        await producer.connect();
      });

      it('should publish a message to the correct stream', async () => {
        const msg: StreamMessage<{ type: string }> = {
          key: 'msg-key',
          value: { type: 'TEST' },
        };
        await producer.publish('test-topic', msg);
        expect(mockRedis.xadd.calledOnce).to.be.true;
        const args = mockRedis.xadd.firstCall.args;
        expect(args[0]).to.equal('test-topic');
        expect(args[1]).to.equal('MAXLEN');
        expect(args[2]).to.equal('~');
        expect(args[3]).to.equal('5000');
        expect(args[4]).to.equal('*');
        expect(args).to.include('key');
        expect(args).to.include('msg-key');
      });

      describe('a message handed over as JSON text, with ENVELOPE_SIGN on', () => {
        const ORG = '6b0900000000000000000a01';
        const OTHER = '6b0900000000000000000b02';
        const text = (payload: unknown) => JSON.stringify({ eventType: 'appEnabled', timestamp: 1, payload });
        let saved: string | undefined;
        const sent = () => {
          const args = mockRedis.xadd.firstCall.args;
          return JSON.parse(args[args.indexOf('value') + 1]);
        };
        const inOrg = <T>(org: string, fn: () => Promise<T>) =>
          runWithOrgContext(makeOrgContext({ orgId: org, userId: null, kind: 'service', source: 'test' }), fn);

        beforeEach(() => {
          saved = process.env.ENVELOPE_SIGN;
          process.env.ENVELOPE_SIGN = 'true';
          const key = deriveKey('text-signing-test');
          configureEnvelope(async () => [key], null, key);
        });
        afterEach(() => {
          configureEnvelope(null);
          if (saved === undefined) delete process.env.ENVELOPE_SIGN;
          else process.env.ENVELOPE_SIGN = saved;
        });

        it('is signed under the org bound at publish, as an object', async () => {
          await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value: text({ orgId: ORG, apps: ['x'] }) }));
          const v = sent();
          expect(v.ctx?.orgId).to.equal(ORG);
          expect(JSON.parse(v.payload)).to.deep.include({ orgId: ORG, apps: ['x'] });
        });

        it('is sent as before when no org is bound (it cannot be signed)', async () => {
          const value = text({ orgId: ORG });
          await producer.publish('sync-events', { key: 'k', value });
          expect(sent()).to.equal(value);
        });

        it('is sent as before when it names another org than the one bound (never signed for another org)', async () => {
          const value = text({ orgId: OTHER });
          await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value }));
          expect(sent()).to.equal(value);
        });

        for (const [label, value] of [
          ['text that is not JSON', 'not json'],
          ['JSON with no payload object', JSON.stringify({ eventType: 'x', payload: 'text' })],
          ['a JSON list', JSON.stringify([1, 2])],
        ] as const) {
          it(`${label} is sent as before`, async () => {
            await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value }));
            expect(sent()).to.equal(value);
          });
        }

        it('text that already carries a ctx, naming another org, is sent as before (its ctx is never taken as signed)', async () => {
          const value = JSON.stringify({ eventType: 'x', ctx: { orgId: OTHER, sig: 'forged' }, payload: { orgId: OTHER } });
          await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value }));
          expect(sent()).to.equal(value);
        });

        it('text that carries a ctx and names the bound org is signed afresh, never with the ctx it carried', async () => {
          const value = JSON.stringify({ eventType: 'x', ctx: { orgId: OTHER, sig: 'forged' }, payload: { orgId: ORG } });
          await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value }));
          const v = sent();
          expect(v.ctx?.orgId).to.equal(ORG);
          expect(v.ctx?.sig).to.not.equal('forged');
        });

        it('with signing off, text is sent exactly as before', async () => {
          process.env.ENVELOPE_SIGN = 'false';
          const value = text({ orgId: ORG });
          await inOrg(ORG, () => producer.publish('sync-events', { key: 'k', value }));
          expect(sent()).to.equal(value);
        });
      });

      it('should JSON-stringify the message value', async () => {
        const msg: StreamMessage<{ data: number }> = {
          key: 'k',
          value: { data: 42 },
        };
        await producer.publish('topic', msg);
        const args = mockRedis.xadd.firstCall.args;
        const valueIdx = args.indexOf('value');
        // Every published event carries an event id (a UUID at publish), signed or not.
        const { eventId, ...body } = JSON.parse(args[valueIdx + 1]);
        expect(body).to.deep.equal({ data: 42 });
        expect(eventId).to.match(/^[0-9a-f-]{36}$/);
      });

      it('should include headers when present', async () => {
        const msg: StreamMessage<string> = {
          key: 'hdr-key',
          value: 'payload',
          headers: { 'x-custom': 'abc' },
        };
        await producer.publish('topic', msg);
        const args = mockRedis.xadd.firstCall.args;
        expect(args).to.include('headers');
        const headersIdx = args.indexOf('headers');
        expect(JSON.parse(args[headersIdx + 1])).to.deep.equal({ 'x-custom': 'abc' });
      });

      it('should not include headers field when absent', async () => {
        const msg: StreamMessage<string> = { key: 'k', value: 'v' };
        await producer.publish('topic', msg);
        const args = mockRedis.xadd.firstCall.args;
        expect(args).to.not.include('headers');
      });

      it('should throw MessageBrokerError when xadd fails', async () => {
        mockRedis.xadd.rejects(new Error('Stream unavailable'));
        try {
          await producer.publish('fail-topic', { key: 'k', value: 'v' });
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
          expect((error as Error).message).to.include('Error publishing to Redis stream fail-topic');
        }
      });

    });

    describe('ensureConnection (producer)', () => {
      it('should auto-connect via ensureConnection if not connected', async () => {
        // Do NOT call producer.connect() first — no nested beforeEach here
        const msg: StreamMessage<string> = { key: 'k', value: 'v' };
        await producer.publish('topic', msg);
        expect(mockRedis.connect.called).to.be.true;
        expect(mockRedis.xadd.calledOnce).to.be.true;
      });
    });

    describe('platform events', () => {
      let published: any[];
      let off: () => void;
      beforeEach(async () => {
        published = [];
        off = onPlatformEvent('message.published', (payload) => {
          published.push(payload);
        });
        await producer.connect();
      });
      afterEach(() => off());

      it('announces a published message without its payload or key', async () => {
        await producer.publish('sync-events', {
          key: 'key-SEEDED',
          value: { eventType: 'connector.sync', payload: { text: 'SEEDED-payload-text' } },
        });
        expect(published).to.have.length(1);
        expect(Object.keys(published[0]).sort()).to.deep.equal(
          ['broker', 'durationSeconds', 'messageType', 'outcome', 'topic'],
        );
        expect(published[0]).to.include({
          broker: 'redis', topic: 'sync-events', messageType: 'connector.sync', outcome: 'success',
        });
        expect(JSON.stringify(published)).not.to.include('SEEDED');
      });

      it('announces failure when the stream write fails', async () => {
        mockRedis.xadd.rejects(new Error('down'));
        try {
          await producer.publish('sync-events', { key: 'k', value: { eventType: 'e1' } });
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
        }
        expect(published.map((p) => p.outcome)).to.deep.equal(['failure']);
      });

      it('announces each message of a batch, all as failed when the batch is reported failed', async () => {
        const pipeline = { xadd: sinon.stub().returnsThis(), exec: sinon.stub().resolves([]) };
        mockRedis.pipeline.returns(pipeline);
        const batch = [
          { key: 'a', value: { eventType: 'e1' } },
          { key: 'b', value: { eventType: 'e2' } },
        ];
        await producer.publishBatch('t', batch);
        pipeline.exec.resolves([[null, '1-0'], [new Error('no'), null]]);
        try {
          await producer.publishBatch('t', batch);
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
        }
        expect(published.map((p) => [p.messageType, p.outcome])).to.deep.equal([
          ['e1', 'success'], ['e2', 'success'], ['e1', 'failure'], ['e2', 'failure'],
        ]);
      });
    });

    describe('publishBatch', () => {
      let mockPipeline: any;

      beforeEach(async () => {
        mockPipeline = {
          xadd: sinon.stub().returnsThis(),
          exec: sinon.stub().resolves([]),
        };
        mockRedis.pipeline.returns(mockPipeline);
        await producer.connect();
      });

      it('should send multiple messages via pipeline', async () => {
        const msgs: StreamMessage<string>[] = [
          { key: 'k1', value: 'v1' },
          { key: 'k2', value: 'v2' },
          { key: 'k3', value: 'v3' },
        ];
        await producer.publishBatch('batch-topic', msgs);
        expect(mockPipeline.xadd.callCount).to.equal(3);
        expect(mockPipeline.exec.calledOnce).to.be.true;
      });

      it('should include headers in batch messages', async () => {
        const msgs: StreamMessage<string>[] = [
          { key: 'k1', value: 'v1', headers: { 'h1': 'hv1' } },
        ];
        await producer.publishBatch('topic', msgs);
        const args = mockPipeline.xadd.firstCall.args;
        expect(args).to.include('headers');
      });

      it('should throw MessageBrokerError when pipeline exec fails', async () => {
        mockPipeline.exec.rejects(new Error('Pipeline failed'));
        try {
          await producer.publishBatch('t', [{ key: 'k', value: 'v' }]);
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
        }
      });

      it('should throw MessageBrokerError when some pipeline entries fail', async () => {
        // Simulate partial failure: one success, one error
        const pipelineError = new Error('XADD failed for entry');
        mockPipeline.exec.resolves([
          [null, '1-0'],       // success
          [pipelineError, null], // failure
        ]);
        try {
          await producer.publishBatch('topic', [
            { key: 'k1', value: 'v1' },
            { key: 'k2', value: 'v2' },
          ]);
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
          expect((error as Error).message).to.include('Error publishing batch to Redis stream');
        }
      });
    });

    describe('healthCheck', () => {
      it('should return true when publish succeeds', async () => {
        await producer.connect();
        const result = await producer.healthCheck();
        expect(result).to.be.true;
        expect(mockRedis.xadd.calledOnce).to.be.true;
        const args = mockRedis.xadd.firstCall.args;
        expect(args[0]).to.equal('health-check');
      });

      it('should return false when publish fails', async () => {
        await producer.connect();
        mockRedis.xadd.rejects(new Error('xadd error'));
        const result = await producer.healthCheck();
        expect(result).to.be.false;
        expect(
          mockLogger.warn.calledWithMatch(
            'Redis Streams producer health check failed',
          ),
        ).to.be.true;
      });
    });
  });

  // ================================================================
  // BaseRedisStreamsConsumerConnection
  // ================================================================
  describe('BaseRedisStreamsConsumerConnection', () => {
    let consumer: any;

    beforeEach(() => {
      class TestRedisConsumer extends BaseRedisStreamsConsumerConnection {
        constructor(config: RedisBrokerConfig, logger: any) {
          super(config, logger);
        }
      }
      consumer = new TestRedisConsumer(defaultConfig, mockLogger);
    });

    describe('constructor', () => {
      it('should set groupId from config', () => {
        expect(consumer.groupId).to.equal('test-group');
      });

      it('should use clientId-group as default groupId when not provided', () => {
        class TestC extends BaseRedisStreamsConsumerConnection {
          constructor(config: RedisBrokerConfig, logger: any) { super(config, logger); }
        }
        const c = new TestC({ ...defaultConfig, groupId: undefined }, mockLogger);
        expect(c.groupId).to.equal('test-client-group');
      });

      it('should set consumerId from config clientId', () => {
        expect(consumer.consumerId).to.equal('test-client');
      });
    });

    describe('connect', () => {
      it('should connect the consumer and set initialized to true', async () => {
        await consumer.connect();
        // connect called twice: once for redis, once for ackRedis (same mock)
        expect(mockRedis.connect.called).to.be.true;
        expect(consumer.isConnected()).to.be.true;
        expect(mockLogger.info.calledWithMatch('Successfully connected Redis Streams consumer')).to.be.true;
      });

      it('should not reconnect if already connected', async () => {
        const countBefore = mockRedis.connect.callCount;
        await consumer.connect();
        await consumer.connect();
        // Only one connect() call (the first) should add new calls
        expect(mockRedis.connect.callCount).to.equal(countBefore + 2);
      });

      it('should throw MessageBrokerError on connection failure', async () => {
        mockRedis.connect.rejects(new Error('Connection refused'));
        try {
          await consumer.connect();
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
          expect((error as Error).message).to.include('Failed to connect Redis Streams consumer');
        }
        expect(consumer.isConnected()).to.be.false;
      });
    });

    describe('disconnect', () => {
      it('should disconnect and set initialized to false', async () => {
        await consumer.connect();
        await consumer.disconnect();
        // quit called twice: once for redis, once for ackRedis (same mock)
        expect(mockRedis.quit.called).to.be.true;
        expect(consumer.isConnected()).to.be.false;
        expect(mockLogger.info.calledWithMatch('Successfully disconnected Redis Streams consumer')).to.be.true;
      });

      it('should do nothing when not connected', async () => {
        await consumer.disconnect();
        expect(mockRedis.quit.called).to.be.false;
      });

      it('should handle disconnect errors gracefully', async () => {
        await consumer.connect();
        mockRedis.quit.rejects(new Error('Disconnect failed'));
        await consumer.disconnect();
        expect(mockLogger.error.calledOnce).to.be.true;
      });
    });

    describe('subscribe', () => {
      beforeEach(async () => {
        await consumer.connect();
      });

      it('should create consumer groups for each topic', async () => {
        await consumer.subscribe(['topic-a', 'topic-b']);
        expect(mockRedis.xgroup.callCount).to.equal(2);
      });

      it('should handle BUSYGROUP error gracefully', async () => {
        const error = new Error('BUSYGROUP Consumer Group name already exists');
        mockRedis.xgroup.rejects(error);
        await consumer.subscribe(['topic-a']);
        expect(mockLogger.debug.called).to.be.true;
      });

      it('should throw MessageBrokerError for non-BUSYGROUP errors', async () => {
        mockRedis.xgroup.rejects(new Error('Connection lost'));
        try {
          await consumer.subscribe(['topic-a']);
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(MessageBrokerError);
          expect((error as Error).message).to.include('Failed to subscribe to Redis stream');
        }
      });

      it('should deduplicate subscribed topics', async () => {
        await consumer.subscribe(['topic-a', 'topic-b']);
        await consumer.subscribe(['topic-b', 'topic-c']);
        expect(consumer.subscribedTopics).to.deep.equal(['topic-a', 'topic-b', 'topic-c']);
      });

      it('should use $ offset by default and 0 when fromBeginning', async () => {
        await consumer.subscribe(['topic-a'], false);
        const firstArgs = mockRedis.xgroup.firstCall.args;
        expect(firstArgs).to.include('$');

        mockRedis.xgroup.resetHistory();
        await consumer.subscribe(['topic-b'], true);
        const secondArgs = mockRedis.xgroup.firstCall.args;
        expect(secondArgs).to.include('0');
      });
    });

    describe('consume', () => {
      beforeEach(async () => {
        await consumer.connect();
      });

      it('should set running to true and start consume loop', async () => {
        await consumer.consume(sinon.stub().resolves());
        expect(consumer.running).to.be.true;
        expect(consumer.consumeLoopPromise).to.not.be.null;
        consumer.running = false;
      });
    });

    describe('xreadGroupGrouped (R1)', () => {
      // On Redis Cluster / MemoryDB, `XREADGROUP STREAMS a b` is a CROSSSLOT
      // error the moment `a` and `b` hash to different slots -- which lane
      // streams (`record-events.0..7`) reliably do. StreamReadPlanner splits
      // the read into one call per slot; these pin what that split must do
      // when one slot's node is unhealthy.
      beforeEach(() => {
        consumer.subscribedTopics = ['lane-a', 'lane-b'];
        // Two distinct slots -> two groups -> two XREADGROUP calls.
        currentProvider.keySlot.callsFake((key: string) => (key === 'lane-a' ? 1 : 2));
      });

      it('issues one XREADGROUP per slot group', async () => {
        mockRedis.xreadgroup.resolves([]);

        await consumer.xreadGroupGrouped();

        expect(mockRedis.xreadgroup.callCount).to.equal(2);
        const streamsArgs = mockRedis.xreadgroup
          .getCalls()
          .map((call: any) => call.args.slice(call.args.indexOf('STREAMS') + 1));
        expect(streamsArgs).to.deep.equal([
          ['lane-a', '>'],
          ['lane-b', '>'],
        ]);
      });

      it('keeps a healthy group\'s messages when another group fails', async () => {
        // Once XREADGROUP `>` hands a message out it is in that consumer's
        // PEL and `>` will never return it again. Letting one failing group
        // reject the whole call would strand the other group's entries until
        // an idle XAUTOCLAIM pass -- or forever, under steady traffic.
        const entries = [['lane-b', [['1-1', ['value', '{}']]]]];
        mockRedis.xreadgroup
          .onFirstCall()
          .rejects(new Error('CLUSTERDOWN The cluster is down'))
          .onSecondCall()
          .resolves(entries);

        const result = await consumer.xreadGroupGrouped();

        expect(result).to.deep.equal(entries);
        expect(mockLogger.warn.calledWithMatch('XREADGROUP failed for slot group')).to.be.true;
      });

      it('propagates the failure when no group produced anything', async () => {
        mockRedis.xreadgroup.rejects(new Error('CLUSTERDOWN The cluster is down'));

        try {
          await consumer.xreadGroupGrouped();
          expect.fail('Should have thrown');
        } catch (error) {
          expect((error as Error).message).to.include('CLUSTERDOWN');
        }
      });

      it('uses one call with the full block budget on standalone', async () => {
        // `keySlot` returns 0 for every key on standalone, so every stream
        // lands in one group and the call shape is unchanged from before
        // the planner existed.
        currentProvider.keySlot.returns(0);
        mockRedis.xreadgroup.resolves(null);

        await consumer.xreadGroupGrouped();

        expect(mockRedis.xreadgroup.callCount).to.equal(1);
        const args = mockRedis.xreadgroup.firstCall.args;
        expect(args[args.indexOf('BLOCK') + 1]).to.equal(String(consumer.blockMs));
      });
    });

    describe('pause', () => {
      it('should be a no-op for running state', () => {
        consumer.running = true;
        consumer.pause(['t1']);
        expect(consumer.running).to.be.true;
      });
    });

    describe('resume', () => {
      it('should be a no-op', () => {
        consumer.resume(['t1']);
        expect(mockLogger.debug.called).to.be.false;
      });
    });

    describe('ensureConnection', () => {
      it('should auto-connect when not connected', async () => {
        // Not connected yet (initialized=false, status=ready)
        expect(consumer.isConnected()).to.be.false;
        // ensureConnection is protected; invoke indirectly via subscribe
        await consumer.subscribe(['topic-a']);
        expect(mockRedis.connect.called).to.be.true;
        expect(consumer.isConnected()).to.be.true;
      });
    });

    describe('disconnect with active consume loop', () => {
      it('should wait for consume loop to finish before disconnecting', async () => {
        await consumer.connect();
        await consumer.subscribe(['topic-a']);

        // xreadgroup: return null immediately, then stop loop
        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount >= 2) consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);

        // Let the loop iterate briefly
        await new Promise((r) => setTimeout(r, 50));

        await consumer.disconnect();
        expect(consumer.consumeLoopPromise).to.be.null;
        expect(consumer.isConnected()).to.be.false;
      });
    });

    describe('read count', () => {
      const countArg = (args: unknown[]) => args[args.indexOf('COUNT') + 1];

      async function runOnePass(c: any): Promise<void> {
        await c.connect();
        await c.subscribe(['test-stream']);
        mockRedis.xreadgroup.callsFake(async () => {
          c.running = false;
          return null;
        });
        await c.consume(sinon.stub().resolves());
        await c.consumeLoopPromise;
      }

      it('reads and reclaims 10 entries at a time by default', async () => {
        await runOnePass(consumer);

        expect(countArg(mockRedis.xreadgroup.firstCall.args)).to.equal('10');
        expect(countArg(mockRedis.xautoclaim.firstCall.args)).to.equal('10');
      });

      it('uses readCount for both the read and the reclaim', async () => {
        class OneAtATime extends BaseRedisStreamsConsumerConnection {}
        const c = new OneAtATime({ ...defaultConfig, readCount: 1 }, mockLogger);

        await runOnePass(c);

        expect(countArg(mockRedis.xreadgroup.firstCall.args)).to.equal('1');
        expect(countArg(mockRedis.xautoclaim.firstCall.args)).to.equal('1');
      });
    });

    describe('org context', () => {
      const KEY = deriveKey('redis-test');
      beforeEach(async () => {
        await consumer.connect();
        await consumer.subscribe(['test-stream']);
        configureEnvelope(async () => [KEY]);
      });
      afterEach(() => configureEnvelope(null));

      const drain = async (value: unknown, handler: sinon.SinonStub) => {
        mockRedis.xautoclaim.onFirstCall().resolves(['0-0', [['1-0', ['key', 'k', 'value', JSON.stringify(value)]]], []]);
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;
      };

      it('binds the signed org for the handler and acks', async () => {
        let org: string | undefined;
        const handler = sinon.stub().callsFake(async () => { org = currentOrgContext().orgId as string; });
        const ctx = makeOrgContext({ orgId: 'org_a', userId: 'u', kind: 'user', source: 'jwt' });
        await drain(sign(KEY, 'test-stream', { orgId: 'org_a' }, ctx), handler);
        expect(org).to.equal('org_a');
        expect(mockRedis.xack.called).to.be.true;
      });

      it('a handler can heartbeat its delivery: claimed again by this consumer only while it owns it, its delivery count unchanged', async () => {
        const handler = sinon.stub().callsFake(async () => {
          await deliveryHeartbeat()?.();
        });
        const ctx = makeOrgContext({ orgId: 'org_a', userId: 'u', kind: 'user', source: 'jwt' });
        await drain(sign(KEY, 'test-stream', { orgId: 'org_a' }, ctx), handler);
        expect(mockRedis.xclaim.called).to.be.false;
        expect(mockRedis.eval.calledOnce).to.be.true;
        const [script, keys, stream, group, owner, entry] = mockRedis.eval.firstCall.args;
        expect([keys, stream, group, entry]).to.deep.equal([1, 'test-stream', consumer['groupId'], '1-0']);
        expect(owner).to.equal(consumer['consumerId']);
        // The owner check and the claim run as one script: the claim names the owner the check read.
        expect(script).to.match(/XPENDING', KEYS\[1\], ARGV\[1\], ARGV\[3\], ARGV\[3\], 1, ARGV\[2\]\) == 0 then return 0/);
        expect(script).to.match(/XCLAIM', KEYS\[1\], ARGV\[1\], ARGV\[2\], 0, ARGV\[3\], 'JUSTID'/);
      });

      it('a forged ctx is dropped (acked) and never reaches the handler', async () => {
        const handler = sinon.stub().resolves();
        const ctx = makeOrgContext({ orgId: 'org_a', userId: 'u', kind: 'user', source: 'jwt' });
        const forged: any = sign(KEY, 'test-stream', { orgId: 'org_a' }, ctx);
        forged.ctx.orgId = 'org_b';
        await drain(forged, handler);
        expect(handler.called).to.be.false;
        expect(mockRedis.xack.called).to.be.true;
      });

      it('announces an entry whose value or headers are not JSON as unparseable', async () => {
        const consumed: any[] = [];
        const off = onPlatformEvent('message.consumed', (payload) => {
          consumed.push(payload);
        });
        try {
          mockRedis.xautoclaim.onFirstCall().resolves([
            '0-0',
            [
              [`${Date.now() - 3000}-0`, ['key', 'key-SEEDED', 'value', '{not json SEEDED']],
              ['6-0', ['key', 'k', 'value', '{"eventType":"orgUpdated"}', 'headers', 'not json SEEDED']],
            ],
            [],
          ]);
          mockRedis.xreadgroup.callsFake(async () => {
            consumer.running = false;
            return null;
          });
          const handler = sinon.stub().resolves();
          await consumer.consume(handler);
          await consumer.consumeLoopPromise;

          expect(handler.called).to.equal(false);
          expect(consumed.map((c) => [c.broker, c.topic, c.messageType, c.outcome])).to.deep.equal([
            ['redis', 'test-stream', 'unknown', 'unparseable'],
            ['redis', 'test-stream', 'unknown', 'unparseable'],
          ]);
          expect(consumed[0].lagMs).to.be.within(3000, 60_000);
          expect(JSON.stringify(consumed)).not.to.include('SEEDED');
        } finally {
          off();
        }
      });

      it('announces each delivery with its outcome and the lag its entry id gives', async () => {
        const consumed: any[] = [];
        const off = onPlatformEvent('message.consumed', (payload) => {
          consumed.push(payload);
        });
        try {
          const ctx = makeOrgContext({ orgId: 'org_a', userId: 'u', kind: 'user', source: 'jwt' });
          const good = sign(KEY, 'test-stream', { orgId: 'org_a' }, ctx, undefined, 'orgUpdated');
          const forged: any = sign(KEY, 'test-stream', { orgId: 'org_a' }, ctx, undefined, 'orgUpdated');
          forged.ctx.orgId = 'org_b';
          const entry = (value: unknown, id: string) => [id, ['key', 'key-SEEDED', 'value', JSON.stringify(value)]];
          mockRedis.xautoclaim.onFirstCall().resolves([
            '0-0',
            [entry(good, `${Date.now() - 3000}-0`), entry(forged, '5-0'), entry(good, `${Date.now()}-1`)],
            [],
          ]);
          mockRedis.xreadgroup.callsFake(async () => {
            consumer.running = false;
            return null;
          });
          const handler = sinon.stub();
          handler.onFirstCall().resolves();
          handler.onSecondCall().rejects(new Error('handler failed'));
          await consumer.consume(handler);
          await consumer.consumeLoopPromise;

          expect(consumed.map((c) => [c.broker, c.topic, c.messageType, c.outcome])).to.deep.equal([
            ['redis', 'test-stream', 'orgUpdated', 'success'],
            ['redis', 'test-stream', 'orgUpdated', 'rejected'],
            ['redis', 'test-stream', 'orgUpdated', 'failure'],
          ]);
          expect(consumed[0].lagMs).to.be.within(3000, 60_000);
          expect(consumed[0].durationSeconds).to.be.at.least(0);
          expect(JSON.stringify(consumed)).not.to.include('SEEDED');
        } finally {
          off();
        }
      });

      it('an event delivered twice (a reclaimed entry and a replayed copy) runs once and both are acked', async () => {
        const inbox = new MemInbox();
        configureInbox(inbox);
        try {
          const handler = sinon.stub().resolves();
          const m = sign(KEY, 'test-stream', { orgId: 'org_a' }, makeOrgContext({ orgId: 'org_a', userId: 'u', kind: 'user', source: 'jwt' }));
          const fields = ['key', 'k', 'value', JSON.stringify(m)];
          mockRedis.xautoclaim.onFirstCall().resolves(['0-0', [['1-0', fields], ['2-0', fields]], []]);
          mockRedis.xreadgroup.callsFake(async () => { consumer.running = false; return null; });
          await consumer.consume(handler);
          await consumer.consumeLoopPromise;
          expect(handler.callCount).to.equal(1);
          expect(mockRedis.xack.args.map((a: unknown[]) => a[2])).to.include.members(['1-0', '2-0']);
          expect([...inbox.rows]).to.deep.equal([`org_a|test-group|${m.ctx.eventId}`]);
        } finally {
          configureInbox(null);
        }
      });

      it('the consume loop does not keep the caller org context', async () => {
        let ambient: unknown = 'unset';
        const handler = sinon.stub().callsFake(async () => { ambient = orgContextStorage.getStore(); });
        mockRedis.xautoclaim.onFirstCall().resolves(['0-0', [['1-0', ['key', 'k', 'value', JSON.stringify({ n: 1 })]]], []]);
        mockRedis.xreadgroup.callsFake(async () => { consumer.running = false; return null; });
        await runWithOrgContext(makeOrgContext({ orgId: 'org_a', userId: null, kind: 'user', source: 'jwt' }), () =>
          consumer.consume(handler));
        await consumer.consumeLoopPromise;
        expect(ambient).to.equal(undefined);
      });
    });

    describe('drainPending', () => {
      beforeEach(async () => {
        await consumer.connect();
        await consumer.subscribe(['test-stream']);
      });

      it('keeps scanning past an empty page whose cursor is not exhausted', async () => {
        // Redis returns this when the scanned window held only fresh entries.
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves(['11-0', [], []])
          .onSecondCall()
          .resolves([
            '0-0',
            [['11-0', ['key', 'stale', 'value', JSON.stringify({ n: 11 })]]],
            [],
          ]);
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        const startIds = mockRedis.xautoclaim.getCalls().map((c) => c.args[4]);
        expect(startIds).to.deep.equal(['0-0', '11-0']);
        expect(handler.calledOnce).to.be.true;
        expect(handler.firstCall.args[0].key).to.equal('stale');
      });

      it('should recover pending messages via XAUTOCLAIM', async () => {
        // First call returns a pending entry, second returns empty
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves([
            '0-0',
            [
              [
                '1-0',
                [
                  'key',
                  'pending-key',
                  'value',
                  JSON.stringify({ recovered: true }),
                ],
              ],
            ],
            [],
          ])
          .onSecondCall()
          .resolves(['0-0', [], []]);

        // Stop consumeLoop after drainPending
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.calledOnce).to.be.true;
        expect(handler.firstCall.args[0].key).to.equal('pending-key');
        expect(handler.firstCall.args[0].value).to.deep.equal({
          recovered: true,
        });
        expect(mockRedis.xack.called).to.be.true;
      });

      it('should recover pending messages with headers', async () => {
        const headers = { 'x-trace': 'abc' };
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves([
            '0-0',
            [
              [
                '1-0',
                [
                  'key',
                  'k',
                  'value',
                  JSON.stringify('v'),
                  'headers',
                  JSON.stringify(headers),
                ],
              ],
            ],
            [],
          ])
          .onSecondCall()
          .resolves(['0-0', [], []]);

        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.firstCall.args[0].headers).to.deep.equal(headers);
      });

      it('should ack and skip entries without value field', async () => {
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves([
            '0-0',
            [['1-0', ['key', 'k']]],  // no value field
            [],
          ])
          .onSecondCall()
          .resolves(['0-0', [], []]);

        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.called).to.be.false;
        expect(mockRedis.xack.calledOnce).to.be.true;
      });

      it('pending entries the retention trimmed are one ERROR with their count', async () => {
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves(['0-0', [], ['1-0', '2-0']]);
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        await consumer.consume(sinon.stub().resolves());
        await consumer.consumeLoopPromise;

        const trimmed = mockLogger.error.withArgs(
          'Pending messages were trimmed before they were handled',
        );
        expect(trimmed.callCount).to.equal(1);
        expect(trimmed.firstCall.args[1]).to.include({
          stream: 'test-stream',
          count: 2,
        });
      });

      it('a recovered entry that fails again is a WARNING with its delivery number, and the drain continues', async () => {
        mockRedis.xpending.resolves([['1-0', 'consumer', 60_000, 2]]);
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves([
            '0-0',
            [['1-0', ['key', 'k', 'value', 'not-json{{']]],
            [],
          ])
          .onSecondCall()
          .resolves(['0-0', [], []]);

        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(
          mockLogger.warn.calledWithMatch('Error recovering pending message', {
            attempt: 2,
          }),
        ).to.be.true;
        expect(mockLogger.error.called).to.be.false;
      });

      it('a failed XAUTOCLAIM is a WARNING, counted on the read loop outage', async () => {
        mockRedis.xautoclaim.rejects(new Error('XAUTOCLAIM failed'));
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        await consumer.consume(sinon.stub().resolves());
        await consumer.consumeLoopPromise;
        expect(mockLogger.warn.calledWithMatch('Error during XAUTOCLAIM')).to.be
          .true;
        expect(mockLogger.error.called).to.be.false;
      });

      it('a failed XAUTOCLAIM in a read loop outage of 30 s is its ERROR', async () => {
        mockRedis.xautoclaim.rejects(new Error('XAUTOCLAIM failed'));
        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });
        let now = 0;
        const outage = new OutageLevel(30_000, {
          now: () => now,
          seesRecovery: true,
        });
        outage.failed();
        now = 30_000;
        (consumer as unknown as { outage: OutageLevel }).outage = outage;

        await consumer.consume(sinon.stub().resolves());
        await consumer.consumeLoopPromise;
        expect(
          mockLogger.error.calledWithMatch('Error during XAUTOCLAIM', {
            down_ms: 30_000,
          }),
        ).to.be.true;
      });

      it('should follow nextId pagination until 0-0', async () => {
        // First page: returns entries with nextId != '0-0'
        mockRedis.xautoclaim
          .onFirstCall()
          .resolves([
            '2-0',
            [['1-0', ['key', 'k1', 'value', JSON.stringify('v1')]]],
            [],
          ])
          // Second page: returns entries with nextId == '0-0'
          .onSecondCall()
          .resolves([
            '0-0',
            [['2-0', ['key', 'k2', 'value', JSON.stringify('v2')]]],
            [],
          ])
          .onThirdCall()
          .resolves(['0-0', [], []]);

        mockRedis.xreadgroup.callsFake(async () => {
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.callCount).to.equal(2);
      });
    });

    describe('consumeLoop', () => {
      beforeEach(async () => {
        await consumer.connect();
        await consumer.subscribe(['test-stream']);
      });

      it('should process messages from xreadgroup', async () => {
        const xreadResult = [
          [
            'test-stream',
            [
              [
                '1-0',
                [
                  'key',
                  'msg-key',
                  'value',
                  JSON.stringify({ data: 'hello' }),
                ],
              ],
            ],
          ],
        ];

        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) return xreadResult;
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.calledOnce).to.be.true;
        expect(handler.firstCall.args[0].key).to.equal('msg-key');
        expect(handler.firstCall.args[0].value).to.deep.equal({
          data: 'hello',
        });
        expect(mockRedis.xack.called).to.be.true;
      });

      it('should include headers when present in stream entry', async () => {
        const headers = { 'x-request-id': '123' };
        const xreadResult = [
          [
            'test-stream',
            [
              [
                '1-0',
                [
                  'key',
                  'k',
                  'value',
                  JSON.stringify('v'),
                  'headers',
                  JSON.stringify(headers),
                ],
              ],
            ],
          ],
        ];

        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) return xreadResult;
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.firstCall.args[0].headers).to.deep.equal(headers);
      });

      it('should skip messages without value field and ack them', async () => {
        const xreadResult = [
          [
            'test-stream',
            [['1-0', ['key', 'k']]],  // no value field
          ],
        ];

        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) return xreadResult;
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(handler.called).to.be.false;
        expect(mockRedis.xack.called).to.be.true;
        expect(mockLogger.debug.calledWithMatch('Skipping message without value field')).to.be.true;
      });

      it('a handler that fails on the first delivery is a WARNING (the entry stays pending), and the loop continues', async () => {
        const xreadResult = [
          [
            'test-stream',
            [['1-0', ['key', 'k', 'value', JSON.stringify('v')]]],
          ],
        ];

        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) return xreadResult;
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().rejects(new Error('handler error'));
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(
          mockLogger.warn.calledWithMatch(
            'Error processing Redis stream message',
            { attempt: 1 },
          ),
        ).to.be.true;
        expect(mockLogger.error.called).to.be.false;
      });

      it('XACK failing for 30 s is one ERROR, though the reclaim of its entry runs a successful XPENDING in between', async () => {
        const clock = sinon.useFakeTimers({ now: 1_000_000, toFake: ['Date'] });
        try {
          const fields = ['key', 'k', 'value', JSON.stringify('v')];
          mockRedis.xack.rejects(new Error('NOPERM'));
          mockRedis.xpending.resolves([['1-0', 'consumer', 30_000, 2]]);
          // the start drain finds nothing; the next one, 30 s later, reclaims the entry the failed XACK left pending
          mockRedis.xautoclaim
            .onSecondCall()
            .resolves(['0-0', [['1-0', fields]], []]);
          let callCount = 0;
          mockRedis.xreadgroup.callsFake(async () => {
            callCount++;
            clock.setSystemTime(1_000_000 + (callCount - 1) * 15_000);
            if (callCount === 1) return [['test-stream', [['1-0', fields]]]];
            if (callCount === 4) consumer.running = false;
            return null;
          });

          await consumer.consume(sinon.stub().resolves());
          await consumer.consumeLoopPromise;

          expect(mockRedis.xpending.called, 'the entry was reclaimed').to.be
            .true;
          const alerts = mockLogger.error.withArgs(
            'Redis stream acknowledgements keep failing',
          );
          expect(alerts.callCount).to.equal(1);
          expect(alerts.firstCall.args[1]).to.include({
            command: 'XACK',
            down_ms: 30_000,
          });
        } finally {
          clock.restore();
        }
      });

      it('should warn and continue on unexpected xreadgroup result shape', async () => {
        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) return 'bad-shape';
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(mockLogger.warn.calledWithMatch('Unexpected Redis xreadgroup payload shape')).to.be.true;
        expect(handler.called).to.be.false;
      });

      it('a read that fails is a WARNING and the loop goes on after a backoff', async () => {
        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          if (callCount === 1) throw new Error('xreadgroup failed');
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);
        await consumer.consumeLoopPromise;

        expect(
          mockLogger.warn.calledWithMatch(
            'Error in Redis Streams consume loop',
          ),
        ).to.be.true;
        expect(mockLogger.error.called).to.be.false;
      });

      it('should sleep when no topics are subscribed', async () => {
        // Clear subscribed topics
        consumer.subscribedTopics = [];

        let callCount = 0;
        mockRedis.xreadgroup.callsFake(async () => {
          callCount++;
          consumer.running = false;
          return null;
        });

        const handler = sinon.stub().resolves();
        await consumer.consume(handler);

        // Let the sleep+loop run briefly
        await new Promise((r) => setTimeout(r, 200));
        consumer.running = false;
        await consumer.consumeLoopPromise;

        // xreadgroup should not have been called (loop slept and exited)
        expect(handler.called).to.be.false;
      });
    });

    describe('healthCheck', () => {
      it('should return true when ping succeeds', async () => {
        await consumer.connect();
        const result = await consumer.healthCheck();
        expect(result).to.be.true;
        expect(mockRedis.ping.calledOnce).to.be.true;
      });

      it('should return false when ping fails', async () => {
        await consumer.connect();
        mockRedis.ping.rejects(new Error('ping failed'));
        const result = await consumer.healthCheck();
        expect(result).to.be.false;
        expect(
          mockLogger.warn.calledWithMatch(
            'Redis Streams consumer health check failed',
          ),
        ).to.be.true;
      });
    });
  });

  // ================================================================
  // RedisStreamsAdminService
  // ================================================================
  describe('RedisStreamsAdminService', () => {
    let admin: any;

    beforeEach(() => {
      admin = new RedisStreamsAdminService(defaultConfig, mockLogger);
    });

    describe('constructor', () => {
      it('should create an instance', () => {
        expect(admin).to.exist;
      });
    });

    describe('ensureTopicsExist', () => {
      it('should create streams that do not exist', async () => {
        const topics = [
          { topic: 'record-events', numPartitions: 1, replicationFactor: 1 },
          { topic: 'entity-events', numPartitions: 1, replicationFactor: 1 },
        ];
        mockRedis.exists.resolves(0);
        await admin.ensureTopicsExist(topics);
        // record-events is the base stream plus its eight lanes by default,
        // as the Python services read it; each stream triggers xgroup CREATE
        // + xgroup DESTROY = 2 calls.
        expect(mockRedis.xgroup.callCount).to.equal(2 * (1 + 8 + 1));
      });

      it('should create only the base stream when laning is off', async () => {
        const original = process.env.FAIR_SCHEDULING_LANE_COUNT;
        process.env.FAIR_SCHEDULING_LANE_COUNT = '1';
        try {
          mockRedis.exists.resolves(0);
          await admin.ensureTopicsExist([
            { topic: 'record-events', numPartitions: 1, replicationFactor: 1 },
          ]);
          expect(mockRedis.xgroup.callCount).to.equal(2);
        } finally {
          if (original === undefined) delete process.env.FAIR_SCHEDULING_LANE_COUNT;
          else process.env.FAIR_SCHEDULING_LANE_COUNT = original;
        }
      });

      it('should skip existing streams', async () => {
        const topics = [{ topic: 'existing-stream' }];
        mockRedis.exists.resolves(1);
        await admin.ensureTopicsExist(topics);
        expect(mockRedis.xgroup.called).to.be.false;
      });

      it('should collect per-topic errors and throw', async () => {
        const topics = [{ topic: 'bad-stream' }];
        mockRedis.exists.rejects(new Error('Redis error'));
        try {
          await admin.ensureTopicsExist(topics);
          expect.fail('Should have thrown');
        } catch (error) {
          expect((error as Error).message).to.include('Failed to ensure 1 Redis stream(s)');
        }
        expect(mockLogger.error.called).to.be.true;
      });

      it('should use default topics when none provided', async () => {
        await admin.ensureTopicsExist();
        expect(mockRedis.exists.callCount).to.be.greaterThan(0);
      });
    });

    describe('listTopics', () => {
      it('should return only stream-type keys', async () => {
        mockRedis.scan.resolves(['0', ['stream-1', 'hash-key', 'stream-2']]);
        mockRedis.type
          .onFirstCall().resolves('stream')
          .onSecondCall().resolves('hash')
          .onThirdCall().resolves('stream');

        const result = await admin.listTopics();
        expect(result).to.deep.equal(['stream-1', 'stream-2']);
      });

      it('should return empty array when no streams exist', async () => {
        mockRedis.scan.resolves(['0', []]);
        const result = await admin.listTopics();
        expect(result).to.deep.equal([]);
      });

      it('should handle multiple scan iterations', async () => {
        mockRedis.scan
          .onFirstCall().resolves(['42', ['stream-a']])
          .onSecondCall().resolves(['0', ['stream-b']]);
        mockRedis.type.resolves('stream');

        const result = await admin.listTopics();
        expect(result).to.deep.equal(['stream-a', 'stream-b']);
        expect(mockRedis.scan.callCount).to.equal(2);
      });
    });
  });
});
