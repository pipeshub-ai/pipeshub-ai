/**
 * The dashboard contract against a real MongoDB, for the two files that run it: the one beside the module, in the job every pull
 * request runs, and tests/stores/mongo-dashboard.itest.ts, on a replica set and on a standalone server.
 */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import mongoose, { type Types } from 'mongoose';
import { APP_MONGO_DEFAULT_OPTIONS } from '../../src/libs/repositories/fence';
import { setDashboardRepository } from '../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../src/libs/repositories/user';
import { giveBackDashboards, handOverDashboards } from '../../src/modules/user_management/services/user-lifecycle.service';
import { MongoDashboardRepository } from '../../src/libs/repositories/dashboard/mongo';
import { Dashboard } from '../../src/modules/dashboards/schema/dashboard.schema';
import { Org } from '../../src/modules/user_management/schema/org.schema';
import { Users } from '../../src/modules/user_management/schema/users.schema';
import { asRequestUser } from '../helpers/request-org-context';
import { describeDashboardContract, definition, type DashboardFixture } from './contract/dashboard.contract';
import { describeDashboardModel } from './contract/dashboard.model';
import { describeDashboardLives } from './contract/dashboard-lives.contract';
import { describeDashboardPairs } from './contract/dashboard-pairs.contract';
import { describeDashboardLeaving, type LeavingFixture } from './contract/dashboard-leaving.contract';
import { describeDashboardSharing, describeSharingWithPeople } from '../ee/modules/dashboard-sharing/dashboard-sharing.contract';

type Doc = Record<string, unknown>;

const RENAMED: Record<string, string> = { _id: 'id', orgId: 'org', ownerUserId: 'owner' };
const named = (doc: Doc): Doc => Object.fromEntries(Object.entries(doc).map(([k, v]) => [RENAMED[k] ?? k, v]));
const oid = (id: string): Types.ObjectId => new mongoose.Types.ObjectId(id);
const newId = (): string => new mongoose.Types.ObjectId().toHexString();

/** A date, so nobody's id, that the other store has no need of: `settle` in the repository. */
const ONLY_HERE = 'pendingUntil';

/** The paths of the schema and of what is stored: a pipeline can write one that the schema does not have. */
async function columns(): Promise<string[]> {
  const found = new Set<string>();
  Dashboard.schema.eachPath((path, type) => {
    const inner = (type as unknown as { schema?: mongoose.Schema }).schema;
    if (inner) inner.eachPath((p) => found.add(`${path}.${p}`));
    else found.add(RENAMED[path] ?? path);
  });
  for await (const doc of Dashboard.collection.find<Doc>({}))
    for (const [path, value] of Object.entries(named(doc)))
      if (Array.isArray(value)) for (const v of value as Doc[]) Object.keys(v).forEach((p) => found.add(`${path}.${p}`));
      else found.add(path);
  expect(found.delete(ONLY_HERE), 'still a path of the schema').to.equal(true);
  return [...found];
}

async function bytesRead(fn: () => Promise<unknown>): Promise<number> {
  const client = mongoose.connection.getClient();
  let bytes = 0;
  const count = (e: { reply: unknown }): void => {
    bytes += mongoose.mongo.BSON.calculateObjectSize(e.reply as Doc);
  };
  client.on('commandSucceeded', count);
  try {
    await fn();
  } finally {
    client.off('commandSucceeded', count);
  }
  return bytes;
}

const WRITES = ['insertOne', 'updateOne', 'updateMany', 'findOneAndUpdate', 'deleteOne', 'deleteMany'] as const;

/** As if the process ended there: nothing after the first write reaches the server. */
async function dieAfterFirstWrite(fn: () => Promise<unknown>): Promise<void> {
  const collection = Dashboard.collection as unknown as Record<string, unknown>;
  let written = false;
  for (const name of [...WRITES, 'findOne', 'find', 'aggregate', 'countDocuments']) {
    const real = collection[name] as (...args: unknown[]) => unknown;
    collection[name] = async (...args: unknown[]) => {
      if (written) throw new Error('the process has ended');
      const answer = await real.apply(collection, args);
      written = (WRITES as readonly string[]).includes(name);
      return answer;
    };
  }
  try {
    await fn().catch((e: Error) => {
      if (e.message !== 'the process has ended') throw e;
    });
  } finally {
    for (const name of [...WRITES, 'findOne', 'find', 'aggregate', 'countDocuments']) delete collection[name];
  }
  expect(written, 'something was written').to.equal(true);
}

export function describeMongoDashboards(): void {
  describe('MongoDashboardRepository against a real MongoDB', function () {
    this.timeout(60_000);
    const uri = process.env.MONGO_IT_URI;
    if (!uri) throw new Error('MONGO_IT_URI must be set for the MongoDB tests');
    const repo = new MongoDashboardRepository();

    before(async () => {
      await mongoose.connect(uri, { ...APP_MONGO_DEFAULT_OPTIONS, dbName: `pipeshub_it_${randomUUID().slice(0, 8)}`, monitorCommands: true });
      await Dashboard.syncIndexes();
    });
    after(async () => {
      await mongoose.connection.dropDatabase();
      await mongoose.disconnect();
    });

    const stored = async (orgId: string): Promise<Doc[]> => (await Dashboard.collection.find<Doc>({ orgId: oid(orgId) }).sort({ _id: 1 }).toArray()).map(named);

    const people = (): LeavingFixture => ({
      rsAvailable: process.env.REPLICA_SET_AVAILABLE === 'true',
      newOrg: async () => {
        const name = randomUUID().slice(0, 8);
        const org = await Org.create({ domain: `${name}.example.com`, contactEmail: `owner-${name}@example.com`, accountType: 'business', registeredName: 'Leaving' });
        return String(org._id);
      },
      account: async (orgId, role) => String((await Users.create({ orgId, email: `${randomUUID()}@example.com`, fullName: 'Person', role }))._id),
      setRole: async (orgId, userId, role) => {
        const { matchedCount } = await Users.collection.updateOne({ _id: oid(userId), orgId: oid(orgId) }, { $set: { role } });
        expect(matchedCount).to.equal(1);
      },
      become: async (orgId, userId, state) => {
        const { matchedCount } = await Users.collection.updateOne({ _id: oid(userId), orgId: oid(orgId) }, { $set: state === 'disabled' ? { isDisabled: true } : { kind: 'service' } });
        expect(matchedCount).to.equal(1);
      },
      as: (orgId, fn) => asRequestUser({ orgId }, fn),
      stored,
    });
    describeDashboardLeaving(people);
    describeSharingWithPeople(people, process.env.REPLICA_SET_AVAILABLE === 'true' ? 'here' : 'nowhere');
    describeDashboardLives(people);

    // Where nothing commits together, nothing holds a restore open: elsewhere the new removal waits for the old restore.
    if (process.env.REPLICA_SET_AVAILABLE !== 'true')
      it('a restore that comes late does not keep what a new removal has handed over', async () => {
        const orgId = newId();
        const as = <T>(fn: () => Promise<T>): Promise<T> => asRequestUser({ orgId }, fn);
        const account = async (role: 'admin' | 'member'): Promise<string> => String((await Users.create({ orgId, email: `${randomUUID()}@example.com`, fullName: 'Person', role }))._id);
        const [admin, second, ada] = [await account('admin'), await account('admin'), await account('member')];
        const users = getUserRepository();
        const remove = async (heirUserId: string): Promise<void> => {
          const removed = await users.markDeleted(orgId, ada, { heirUserId, handedOverProjects: [], deletedBy: admin });
          await handOverDashboards(removed!, false);
        };
        const owners = async (): Promise<string[]> => (await stored(orgId)).map((d) => String(d.owner));
        await as(async () => {
          for (let n = 0; n < 3; n += 1) await repo.create({ owner: { orgId, userId: ada }, definition: definition(`d${String(n)}`) });
          await remove(admin);
          expect(await users.noteClosed(orgId, await users.prepareReturn(orgId, [ada]))).to.equal(true);
          const [back] = await users.restoreByEmails(orgId, [(await users.getAny(orgId, ada))!.email]);
          let late = true;
          setDashboardRepository(
            new Proxy(repo, {
              get: (target, name) => {
                const method = Reflect.get(target, name) as unknown;
                if (typeof method !== 'function') return method;
                return async (...args: unknown[]) => {
                  if (name === 'giveBack' && late) {
                    late = false;
                    // meanwhile another request ends this restore, and the person is removed again
                    await giveBackDashboards(orgId, ada, back!.purge);
                    await users.setOpenRestore(orgId, ada, back!.purge!.restoredAt!, null);
                    await remove(second);
                  }
                  return (method as (...a: unknown[]) => unknown).apply(target, args);
                };
              },
            }),
          );
          try {
            expect(await giveBackDashboards(orgId, ada, back!.purge)).to.equal(false);
          } finally {
            setDashboardRepository();
          }
        });
        expect(await owners()).to.deep.equal([second, second, second]);
      });

    const fixture = (): DashboardFixture => ({
      repo,
      newId,
      columns,
      stored,
      bytesRead,
      overwriteDefinition: async (orgId, id, value) => {
        const { matchedCount } = await Dashboard.collection.updateOne({ _id: oid(id), orgId: oid(orgId) }, { $set: { definition: value } });
        expect(matchedCount).to.equal(1);
      },
      dieAfterFirstWrite,
    });
    describeDashboardContract(fixture);
    describeDashboardModel(fixture);
    describeDashboardSharing(fixture);
    describeDashboardPairs(fixture);

    it('counts what a person has, and finds a free place for one more, without reading a dashboard: one can hold 3 MB', async () => {
      const [orgId, userId] = [newId(), newId()];
      for (const title of ['x', 'y']) await repo.create({ owner: { orgId, userId }, definition: definition(title) });
      const mine = { orgId: oid(orgId), ownerUserId: oid(userId) };
      const places = await Dashboard.collection.find({ ...mine, place: { $gte: 1 } }, { projection: { _id: 0, place: 1 } }).explain('executionStats');
      expect(places.executionStats).to.include({ nReturned: 2, totalDocsExamined: 0 });
      const count = await Dashboard.collection.aggregate([{ $match: mine }, { $group: { _id: 1, n: { $sum: 1 } } }]).explain('executionStats');
      expect(JSON.stringify(count)).to.contain('"totalDocsExamined":0').and.not.match(/"totalDocsExamined":[1-9]/);
    });

    it('deletes a dashboard that was never opened once its time is over, and no other', async () => {
      const at = (await Dashboard.collection.indexes()).filter((i) => i.expireAfterSeconds !== undefined);
      expect(at.map((i) => [i.key, i.expireAfterSeconds])).to.deep.equal([[{ pendingUntil: 1 }, 0]]);
      const [orgId, userId] = [newId(), newId()];
      await repo.create({ owner: { orgId, userId }, definition: definition('x') });
      const [d] = await stored(orgId);
      expect(d, 'without the date it is never deleted').to.not.have.property('pendingUntil');
    });

    it('finds what a restore and an erase look for without reading every dashboard', async () => {
      const [orgId, userId] = [newId(), newId()];
      await repo.create({ owner: { orgId, userId }, definition: definition('x') });
      const person = oid(userId);
      const looksFor: Doc[] = [
        { ownerUserId: person },
        { 'handOvers.userId': person },
        { $or: [{ savedBy: person }, { 'versions.savedBy': person }, { 'shares.principalId': userId }, { 'shares.sharedBy': person }, { 'handOvers.userId': person }] },
      ];
      for (const filter of looksFor) {
        const plan = JSON.stringify(await Dashboard.collection.find({ orgId: oid(orgId), ...filter }).explain('queryPlanner'));
        expect(plan, JSON.stringify(filter)).to.contain('IXSCAN').and.not.contain('COLLSCAN');
      }
    });
  });
}
