/** MONGO_IT_URI and REPLICA_SET_AVAILABLE as in mongo-rest.itest.ts. */
import 'reflect-metadata';
import { randomUUID } from 'node:crypto';
import mongoose from 'mongoose';
import { MongoDocumentRepository } from '../../src/libs/repositories/document/mongo';
import { MongoService } from '../../src/libs/services/mongo.service';
import { UserActivities } from '../../src/modules/auth/schema/userActivities.schema';
import { Org } from '../../src/modules/user_management/schema/org.schema';
import { Users } from '../../src/modules/user_management/schema/users.schema';
import { describeSessionEndingClock } from './contract/session-ending-clock.contract';

const uri = process.env.MONGO_IT_URI;
if (uri === undefined || uri === '') throw new Error('MONGO_IT_URI must be set for the MongoDB tests');

describe('MongoDB session clock', function () {
  this.timeout(120_000);
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: `pipeshub_it_${randomUUID().slice(0, 8)}` });
    await mongo.initialize();
    for (const m of [Users, Org, UserActivities]) await m.init();
  });
  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describeSessionEndingClock('MongoDB', () => ({
    person: async () => {
      const [orgId, userId] = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()];
      const email = `p-${String(userId)}@example.com`;
      const at = { createdAt: new Date(), updatedAt: new Date(), isDeleted: false };
      await Org.collection.insertOne({ _id: orgId, slug: `org-${String(orgId)}`, domain: 'example.com', contactEmail: email, accountType: 'business', registeredName: 'Clock Org', ...at });
      await Users.collection.insertOne({ _id: userId, orgId, slug: `user-${String(userId)}`, fullName: 'Person', email, role: 'member', ...at });
      return { orgId: String(orgId), userId: String(userId), email };
    },
    setDisabled: async (orgId, userId, disabled) => {
      const id = (v: string) => new mongoose.Types.ObjectId(v);
      await Users.collection.updateOne({ _id: id(userId), orgId: id(orgId) }, { $set: { isDisabled: disabled } });
    },
    clock: () => new MongoDocumentRepository().serverClockMs({ fresh: true }),
  }));
});
