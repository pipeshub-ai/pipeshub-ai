/** The item pin contract against a real MongoDB, for the two files that run it: see mongo-dashboard-suite.ts. */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { APP_MONGO_DEFAULT_OPTIONS } from '../../src/libs/repositories/fence';
import { MAX_KEPT_PINS } from '../../src/libs/repositories/item-pin';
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

    it('at the limit gives up the pin it looked at, and not one made of the same item since', async () => {
      const repo = new MongoItemPinRepository();
      const ada = { orgId: newId(), userId: newId() };
      const hidden = Array.from({ length: MAX_KEPT_PINS }, (_, i) => ({ kind: 'artifact' as const, id: `hidden-${String(i)}` }));
      for (const item of hidden) await repo.pin(ada, item, { hidden, unread: [] });
      const oldest = (await repo.list(ada)).at(-1)!;
      const write = ItemPin.updateOne;
      let again: Promise<unknown> | undefined;
      // Taken off and pinned again between the look and the write.
      ItemPin.updateOne = function (this: unknown, ...args: unknown[]) {
        if (again) return Reflect.apply(write, ItemPin, args);
        again = repo.unpin(ada, [oldest]).then(() => repo.pin(ada, oldest, { hidden, unread: [] }));
        return again.then(() => Reflect.apply(write, ItemPin, args));
      } as unknown as typeof write;
      try {
        expect(await repo.pin(ada, { kind: 'artifact', id: 'new' }, { hidden, unread: [] })).to.include({ id: 'new' });
      } finally {
        ItemPin.updateOne = write;
      }
      const ids = (await repo.list(ada)).map((i) => i.id);
      expect(ids).to.have.length(MAX_KEPT_PINS).and.include.members(['new', oldest.id]);
    });

    it('reads a list and an erase through an index', async () => {
      const [orgId, userId] = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()];
      const plan = JSON.stringify(await ItemPin.collection.find({ orgId, userId }).explain('queryPlanner'));
      expect(plan).to.contain('IXSCAN').and.not.contain('COLLSCAN');
    });
  });
}
