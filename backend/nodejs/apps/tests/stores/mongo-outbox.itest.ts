/**
 * MongoOutboxRepository and MongoMailLogRepository against a real MongoDB
 * (standalone and replica set).
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { AsyncLocalStorage } from 'node:async_hooks';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoUnitOfWork } from '../../src/libs/repositories/mongo';
import { MongoOutboxRepository } from '../../src/libs/repositories/outbox/mongo';
import { MongoMailLogRepository } from '../../src/libs/repositories/mail-log/mongo';
import { OutboxEvent } from '../../src/libs/repositories/outbox/schema/outbox.schema';
import { MailModel } from '../../src/modules/mail/schema/mailInfo.schema';
import type { OutboxEventRow } from '../../src/libs/repositories/outbox';
import { toPlain } from '../../src/libs/repositories/plain';
import { describeOutboxContract } from './contract/outbox.contract';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} must be set for the MongoDB tests`);
  return value;
}

describe('MongoOutboxRepository and MongoMailLogRepository against a real MongoDB', function () {
  this.timeout(60000);
  const uri = requireEnv('MONGO_IT_URI');
  const rsFlag = requireEnv('REPLICA_SET_AVAILABLE');
  if (rsFlag !== 'true' && rsFlag !== 'false') {
    throw new Error(`REPLICA_SET_AVAILABLE must be true or false, got '${rsFlag}'`);
  }
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize();
    await OutboxEvent.createCollection();
    await OutboxEvent.syncIndexes();
    await MailModel.createCollection();
  });

  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  const oid = (id: string) => new mongoose.Types.ObjectId(id);
  describeOutboxContract({
    repo: new MongoOutboxRepository(),
    mailLog: new MongoMailLogRepository(),
    uow: new MongoUnitOfWork(rsFlag === 'true'),
    transactional: rsFlag === 'true',
    countWrites: async (fn) => {
      // The driver's write calls a caller made: one made inside another (its insertMany sends through its own
      // bulkWrite) is that one write, while calls side by side count each.
      const driver = require(require.resolve('mongodb', { paths: [require.resolve('mongoose')] })) as { Collection: { prototype: Record<string, (...a: unknown[]) => unknown> } };
      const inside = new AsyncLocalStorage<true>();
      let writes = 0;
      const stubs = ['insertOne', 'insertMany', 'bulkWrite'].map((name) => {
        const original = driver.Collection.prototype[name]!;
        return sinon.stub(driver.Collection.prototype, name).callsFake(function (this: unknown, ...args: unknown[]) {
          if (inside.getStore() === undefined) writes += 1;
          return inside.run(true, () => original.apply(this, args));
        });
      });
      try {
        const out = await fn();
        return { out, writes };
      } finally {
        stubs.forEach((stub) => stub.restore());
      }
    },
    allRows: async () =>
      (await OutboxEvent.find().sort({ createdAt: 1, _id: 1 }).lean()).map((r) =>
        toPlain<OutboxEventRow>(r),
      ),
    clear: async () => {
      await OutboxEvent.deleteMany({});
    },
    setCreatedAt: async (id, at) => {
      await OutboxEvent.collection.updateOne({ _id: oid(id) }, { $set: { createdAt: at } });
    },
    setRow: async (id, set) => {
      await OutboxEvent.collection.updateOne({ _id: oid(id) }, { $set: set });
    },
    mailLogRows: async () => (await MailModel.find().lean()) as unknown as Record<string, unknown>[],
    newId: () => String(new mongoose.Types.ObjectId()),
  });
});
