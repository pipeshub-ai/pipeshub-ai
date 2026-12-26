/**
 * MEM-V2 V1.1 PR 3 (QA-P3-8): on a real Redis broker, one conversation whose sync always fails with an ordinary error
 * (a code fault, not `PartPoisonError`) neither stops the consumers nor holds back the conversations around it: it is
 * retried, then parked as `retry_exhausted`; 30 healthy conversations published behind it all register, and a change
 * published after it is still applied. QA's Kafka probe (`qa-p3r-kafka.itest.ts`, K2) covers the same on Kafka.
 *
 *   test:itest: MONGO_IT_URI (replica set), REDIS_IT_URL (db 14 of it is flushed)
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { Redis } from 'ioredis';
import { MongoService } from '../../../src/libs/services/mongo.service';
import { MongoConversationRepository } from '../../../src/libs/repositories/conversation/mongo';
import { createPartRegistry } from '../../../src/libs/repositories/agent-harness/memory-parts';
import { createMessageProducerForBrokerType } from '../../../src/libs/services/message-broker.factory';
import { BaseRedisStreamsConsumerConnection, RENEW_OWN_CLAIM } from '../../../src/libs/services/redis-streams.service';
import { Logger } from '../../../src/libs/services/logger.service';
import { BrokerTopic, IMessageProducer, MessageBrokerType } from '../../../src/libs/types/messaging.types';
import { PartIngestion } from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import {
  PART_CONSUMER_TUNING,
  PART_REGISTRY_GROUP,
  PartChangeConsumer,
} from '../../../src/modules/agent-harness/application/memory-parts/part-change-consumer';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { CONVERSATION_ORG_ARGS, OrgLedger, scoped } from '../../stores/pg-store-harness';

class PoisonRedisConsumer extends BaseRedisStreamsConsumerConnection {}
const DB = 14;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

describe('MEM-V2 parts registry: one failing conversation on a real Redis broker', function () {
  this.timeout(180_000);
  const url = new URL(process.env.REDIS_IT_URL ?? 'redis://127.0.0.1:6379');
  const logger = Logger.getInstance({ service: 'parts-poison' });
  let mongo: MongoService;
  let redis: Redis;
  let producer: IMessageProducer;

  before(async () => {
    mongo = new MongoService({ uri: process.env.MONGO_IT_URI!, db: `pipeshub_parts_poison_${randomUUID().slice(0, 8)}` });
    await mongo.initialize();
    for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
    redis = new Redis({ host: url.hostname, port: Number(url.port || 6379), db: DB });
    await redis.flushdb();
    producer = createMessageProducerForBrokerType(
      MessageBrokerType.REDIS,
      undefined,
      { type: MessageBrokerType.REDIS, host: url.hostname, port: Number(url.port || 6379), db: DB },
      logger,
    );
  });
  after(async () => {
    await producer?.disconnect();
    redis?.disconnect();
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  it('retries and parks the failing one; the 30 behind it and a later change all register; the consumers keep going', async () => {
    const repo = scoped(new MongoConversationRepository(), new OrgLedger(), CONVERSATION_ORG_ARGS);
    const registry = createPartRegistry(null);
    const ingestion = new PartIngestion(repo, registry);
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const as = <T>(fn: () => Promise<T>) => runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
    const open = async () =>
      (
        await as(() =>
          repo.openSession(
            { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', harnessVersion: 'durable-v1' } as never,
            { messageType: 'user_query', content: `q ${randomUUID()}`, createdAt: new Date(), updatedAt: new Date() } as never,
          ),
        )
      )._id;
    const held = async (s: string) => (await as(() => registry.holdersOfSession(org, s))).length;
    const publish = (sessionId: string) =>
      producer.publish(BrokerTopic.CONVERSATION_CHANGES, {
        key: sessionId,
        value: JSON.stringify({ eventType: 'conversation.changed', payload: { orgId: org, sessionId, kind: 'messages.added', messageIds: [] } }),
      } as never);

    const bad = await open();
    let badCalls = 0;
    const real = ingestion.syncMany.bind(ingestion);
    (ingestion as { syncMany: typeof real }).syncMany = (orgId, targets) => {
      if (targets.some((t) => t.sessionId === bad)) {
        badCalls += 1;
        return Promise.reject(new TypeError('a code fault on this conversation'));
      }
      return real(orgId, targets);
    };
    const parked: string[] = [];
    const config = (clientId: string) =>
      ({ type: MessageBrokerType.REDIS, host: url.hostname, port: Number(url.port || 6379), db: DB, clientId, groupId: PART_REGISTRY_GROUP, ...PART_CONSUMER_TUNING.redis }) as never;
    const consumer = new PartChangeConsumer(
      ingestion,
      (i) => new PoisonRedisConsumer(config(`poison-${String(i)}`), logger),
      { debug() {}, info() {}, warn() {}, error() {} },
      2,
      (kind, reason) => void parked.push(`${kind}:${reason}`),
    );
    await consumer.start();
    try {
      await publish(bad);
      const healthy = await Promise.all(Array.from({ length: 30 }, () => open()));
      for (const s of healthy) await publish(s);
      const t0 = Date.now();
      while ((await Promise.all(healthy.map(held))).some((h) => h === 0) && Date.now() - t0 < 60_000) await sleep(250);
      expect((await Promise.all(healthy.map(held))).filter((h) => h > 0)).to.have.length(30);
      // The failing one is tried a bounded number of times and parked; nothing is redelivered after that.
      while (parked.length === 0 && Date.now() - t0 < 60_000) await sleep(250);
      expect(parked).to.deep.equal(['retry_exhausted:TypeError']);
      const calls = badCalls;
      // The consumers are still reading: a change published afterwards is applied.
      const later = await open();
      await publish(later);
      const t1 = Date.now();
      while ((await held(later)) === 0 && Date.now() - t1 < 30_000) await sleep(250);
      expect(await held(later)).to.equal(1);
      expect(await held(bad)).to.equal(0);
      expect(badCalls).to.equal(calls);
      // XACK follows the handler, so a holder can be visible before its delivery is acknowledged.
      const pendingCounts = async () =>
        ((await redis.xinfo('GROUPS', BrokerTopic.CONVERSATION_CHANGES)) as unknown[][]).map(
          (row) => row[row.indexOf('pending') + 1],
        );
      const t2 = Date.now();
      let pending = await pendingCounts();
      while (pending.some((n) => n !== 0) && Date.now() - t2 < 10_000) {
        await sleep(100);
        pending = await pendingCounts();
      }
      expect(pending).to.deep.equal([0]);
    } finally {
      await consumer.stop();
    }
  });
  it('a heartbeat renews only the claim its consumer still owns', async () => {
    const stream = `heartbeat-${randomUUID().slice(0, 8)}`;
    await redis.xgroup('CREATE', stream, 'g', '$', 'MKSTREAM');
    const id = (await redis.xadd(stream, '*', 'k', 'v'))!;
    await redis.xreadgroup('GROUP', 'g', 'a', 'COUNT', 1, 'STREAMS', stream, '>');
    // b reclaims the entry while a is paused
    await redis.xclaim(stream, 'g', 'b', 0, id);
    await sleep(20);
    const entry = async () => (await redis.xpending(stream, 'g', '-', '+', 1)) as Array<[string, string, number, number]>;
    const [, , idleBefore, deliveries] = (await entry())[0]!;
    expect(await redis.eval(RENEW_OWN_CLAIM, 1, stream, 'g', 'a', id)).to.equal(0);
    const [[, owner, idle, count]] = (await entry()) as [[string, string, number, number]];
    expect([owner, count]).to.deep.equal(['b', deliveries]);
    expect(idle).to.be.at.least(idleBefore);
    // The renewal and the read run in one MULTI, so no client pause between them can add to the idle time read.
    const renewed = (await redis
      .multi()
      .eval(RENEW_OWN_CLAIM, 1, stream, 'g', 'b', id)
      .xpending(stream, 'g', '-', '+', 1)
      .exec()) as Array<[Error | null, unknown]>;
    expect(renewed.map(([error]) => error)).to.deep.equal([null, null]);
    expect(renewed[0]![1]).to.equal(1);
    const [[, ownerAfter, idleAfter, countAfter]] = renewed[1]![1] as [[string, string, number, number]];
    expect([ownerAfter, countAfter]).to.deep.equal(['b', deliveries]);
    expect(idleAfter).to.be.below(idle);
  });
});
