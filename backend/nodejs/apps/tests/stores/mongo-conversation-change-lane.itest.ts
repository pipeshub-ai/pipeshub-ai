/**
 * The conversation change lane on MongoDB (standalone and replica set): see contract/conversation-change-lane.ts.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoConversationRepository } from '../../src/libs/repositories/conversation/mongo';
import { OutboxEvent } from '../../src/libs/repositories/outbox/schema/outbox.schema';
import { MongoOutboxRepository } from '../../src/libs/repositories/outbox/mongo';
import { setOutboxRepository } from '../../src/libs/repositories/outbox';
import { describeConversationChangeLane } from './contract/conversation-change-lane';

describe('The conversation change dispatch lane on MongoDB', function () {
  this.timeout(10 * 60_000);
  const uri = process.env.MONGO_IT_URI;
  if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: `pipeshub_lane_${randomUUID().slice(0, 8)}` });
    await mongo.initialize();
    for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
    for (const model of Object.values(mongoose.models)) await model.syncIndexes();
    setOutboxRepository(new MongoOutboxRepository());
  });
  after(async () => {
    setOutboxRepository();
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeConversationChangeLane({
    repo: new MongoConversationRepository(),
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    clear: async () => {
      await OutboxEvent.deleteMany({});
    },
    append: (_orgId, event) => new MongoOutboxRepository().append(event),
    lagsOf: async (topic, since) =>
      (await OutboxEvent.find({ topic, createdAt: { $gte: since } }, { createdAt: 1, publishedAt: 1 }).lean()).map((r) =>
        r.publishedAt ? new Date(r.publishedAt).getTime() - new Date(r.createdAt as Date).getTime() : Infinity,
      ),
    undelivered: (topic) => OutboxEvent.countDocuments({ topic, status: { $ne: 'published' } }),
  });
});
