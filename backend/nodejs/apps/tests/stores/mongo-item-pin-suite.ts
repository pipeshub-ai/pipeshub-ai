/** The item pin contract against a real MongoDB, for the two files that run it: see mongo-dashboard-suite.ts. */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { APP_MONGO_DEFAULT_OPTIONS } from '../../src/libs/repositories/fence';
import { MongoItemPinRepository } from '../../src/libs/repositories/item-pin/mongo';
import { ItemPin } from '../../src/modules/pins/schema/item-pin.schema';
import { describeItemPinContract } from './contract/item-pin.contract';

type Doc = Record<string, unknown>;

const RENAMED: Record<string, string> = { _id: 'id', orgId: 'org', userId: 'user' };
const newId = (): string => new mongoose.Types.ObjectId().toHexString();

export function describeMongoItemPins(): void {
  describe('MongoItemPinRepository against a real MongoDB', function () {
    this.timeout(60_000);
    const uri = process.env.MONGO_IT_URI;
    if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');

    before(async () => {
      await mongoose.connect(uri, { ...APP_MONGO_DEFAULT_OPTIONS, dbName: `pipeshub_it_${randomUUID().slice(0, 8)}` });
      await ItemPin.syncIndexes();
    });
    after(async () => {
      await mongoose.connection.dropDatabase();
      await mongoose.disconnect();
    });

    const stored = async (filter: Doc): Promise<Doc[]> =>
      (await ItemPin.collection.find<Doc>(filter).toArray()).map((doc) => Object.fromEntries(Object.entries(doc).map(([k, v]) => [RENAMED[k] ?? k, v])));

    describeItemPinContract(() => ({
      repo: new MongoItemPinRepository(),
      newId,
      columns: async () => [...Object.keys(ItemPin.schema.paths).map((p) => RENAMED[p] ?? p), ...(await stored({})).flatMap((d) => Object.keys(d))],
      stored: (orgId) => stored({ orgId: new mongoose.Types.ObjectId(orgId) }),
    }));

    it('reads a list and an erase through an index', async () => {
      const [orgId, userId] = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()];
      const plan = JSON.stringify(await ItemPin.collection.find({ orgId, userId }).explain('queryPlanner'));
      expect(plan).to.contain('IXSCAN').and.not.contain('COLLSCAN');
    });
  });
}
