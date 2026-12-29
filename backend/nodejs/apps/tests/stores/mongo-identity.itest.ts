/**
 * Identity repositories against a real MongoDB, as a replica set and as a single server.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { createServer, type Server } from 'http';
import type { AddressInfo } from 'net';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoUnitOfWork } from '../../src/libs/repositories/mongo';
import { MongoUserRepository } from '../../src/libs/repositories/user/mongo';
import { MongoGroupRepository } from '../../src/libs/repositories/group/mongo';
import { MongoActivityRepository } from '../../src/libs/repositories/activity/mongo';
import { MongoOrgAuthConfigRepository } from '../../src/libs/repositories/org-auth-config/mongo';
import { MongoResetLinkRepository } from '../../src/libs/repositories/reset-link/mongo';
import { MongoSessionFamilyRepository } from '../../src/libs/repositories/session-family/mongo';
import { describeSessionFamilyContract } from './contract/session-family.contract';
import { MongoPictureRepository } from '../../src/libs/repositories/picture/mongo';
import { MongoIdentityPort } from '../../src/libs/repositories/identity/mongo';
import { Users } from '../../src/modules/user_management/schema/users.schema';
import { UserGroups, ACTIVE_GROUP_NAME_INDEX } from '../../src/modules/user_management/schema/userGroup.schema';
import { Org } from '../../src/modules/user_management/schema/org.schema';
import { UserCredentials } from '../../src/modules/auth/schema/userCredentials.schema';
import { UserActivities } from '../../src/modules/auth/schema/userActivities.schema';
import { OrgAuthConfig } from '../../src/modules/auth/schema/orgAuthConfiguration.schema';
import { UsedPasswordResetLink } from '../../src/modules/auth/schema/usedPasswordResetLink.schema';
import { UserDisplayPicture } from '../../src/modules/user_management/schema/userDp.schema';
import { describeIdentityContract } from './contract/identity.contract';
import { describePushHoldContract } from './contract/push-hold.contract';
import { MongoUsedAddressRepository } from '../../src/libs/repositories/used-address/mongo';
import { UsedAddress } from '../../src/modules/user_management/schema/usedAddress.schema';
import { setUserRepository } from '../../src/libs/repositories/user';
import { setOrgRepository } from '../../src/libs/repositories/org';
import { addUpstreams } from '../../src/libs/http/upstream-call';
import { closeAfterReturn, closeBeforeReturn } from '../../src/modules/user_management/services/account-return.service';
import { settleChanges } from '../../src/modules/user_management/services/older-changes.service';
import { answerAddresses } from '../../src/modules/user_management/services/push-addresses.service';
import { confirmHold, listHolds } from '../../src/modules/user_management/services/push-holds.service';
import { setActivityRepository } from '../../src/libs/repositories/activity';
import { setUsedAddressRepository } from '../../src/libs/repositories/used-address';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} must be set for the MongoDB tests`);
  return value;
}

describe('Identity repositories against a real MongoDB', function () {
  this.timeout(120000);
  const uri = requireEnv('MONGO_IT_URI');
  const rsFlag = requireEnv('REPLICA_SET_AVAILABLE');
  if (rsFlag !== 'true' && rsFlag !== 'false') {
    throw new Error(`REPLICA_SET_AVAILABLE must be true or false, got '${rsFlag}'`);
  }
  const rsAvailable = rsFlag === 'true';
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize();
    // Collections must exist before a transaction touches them; indexes before the tests lean on them.
    for (const m of [Users, UserGroups, Org, UserCredentials, UserActivities, OrgAuthConfig, UsedPasswordResetLink, UserDisplayPicture, UsedAddress]) {
      await m.createCollection().catch(() => undefined);
      await m.init();
    }
    // Built by a migration in production, so the suite builds it the same way.
    await UserGroups.collection.createIndex(ACTIVE_GROUP_NAME_INDEX.keys, ACTIVE_GROUP_NAME_INDEX.options);
  });

  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  describe('session-family contract', () => {
    describeSessionFamilyContract({
      repo: new MongoSessionFamilyRepository(),
      newOrg: () => new mongoose.Types.ObjectId().toString(),
      newId: () => randomUUID(),
    });
  });

  describeIdentityContract({
    users: new MongoUserRepository(),
    groups: new MongoGroupRepository(),
    credentials: new MongoIdentityPort(),
    activities: new MongoActivityRepository(),
    orgAuth: new MongoOrgAuthConfigRepository(),
    resetLinks: new MongoResetLinkRepository(),
    pictures: new MongoPictureRepository(),
    identity: new MongoIdentityPort(),
    uow: new MongoUnitOfWork(rsAvailable),
    transactional: rsAvailable,
    adminLease: true,
    newOrg: async () => {
      const org = await Org.create({
        registeredName: 'Contract Org',
        domain: `${randomUUID().slice(0, 8)}.example.com`,
        contactEmail: `owner-${randomUUID().slice(0, 8)}@example.com`,
        accountType: 'business',
        onBoardingStatus: 'configured',
      });
      return String(org._id);
    },
    newId: () => new mongoose.Types.ObjectId().toString(),
    clearOrgAuth: async () => {
      await OrgAuthConfig.deleteMany({});
    },
    storeRemovedSignInMethods: async (orgId, methods) => {
      await OrgAuthConfig.updateOne({ orgId }, { $set: { removedSignInMethods: methods } });
    },
  });

  describePushHoldContract({
    activities: new MongoActivityRepository(),
    users: new MongoUserRepository(),
    usedAddresses: new MongoUsedAddressRepository(),
    newOrg: async () => new mongoose.Types.ObjectId().toString(),
    holdsEveryWrite: false,
    read: async (_org, id) => {
      const row = await Users.collection.findOne({ _id: new mongoose.Types.ObjectId(id) });
      return { hold: row!.pushHold ?? null, life: row!.pushLife ?? null, closedLife: row!.pushClosedLife ?? null };
    },
    suspendByDirectory: async (_org, id, hold) => {
      await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(id) }, { $set: { isDeleted: true, pushHold: hold } });
    },
    leaveUnchecked: async (_org, id) => {
      await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(id) }, { $set: { pushHold: 'unchecked' } });
    },
    forgetHold: async (_org, id) => {
      await Users.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(id) },
        { $unset: { pushHold: '', pushLife: '', pushClosedLife: '' } },
      );
    },
  });

  describe('beside and after an older release, which knows nothing of holds', () => {
    // What it sends to MongoDB for each change of an account, field by field.
    const older = {
      create: async (orgId: string, email: string, extra: Record<string, unknown> = {}) => {
        const _id = new mongoose.Types.ObjectId();
        const at = new Date();
        await Users.collection.insertOne({
          _id, orgId: new mongoose.Types.ObjectId(orgId), email, fullName: 'Made By Older', kind: 'human', role: 'member',
          isDeleted: false, createdAt: at, updatedAt: at, slug: `user-${String(_id)}`, __v: 0, ...extra,
        } as never);
        return String(_id);
      },
      set: async (id: string, $set: Record<string, unknown>, $unset: Record<string, ''> = {}) => {
        await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(id) }, { $set: { ...$set, updatedAt: new Date() }, ...(Object.keys($unset).length ? { $unset } : {}) });
      },
      /** Its entry in the activity log, stored before the account changes and without a mark. */
      entry: async (id: string, activityType: string) => {
        const row = (await Users.collection.findOne({ _id: new mongoose.Types.ObjectId(id) }))!;
        const at = new Date();
        await UserActivities.collection.insertOne({
          userId: row._id, orgId: row.orgId, email: row.email, activityType, ipAddress: '127.0.0.1', isDeleted: false, createdAt: at, updatedAt: at, __v: 0,
        } as never);
      },
      remove: async (id: string) => {
        await older.entry(id, 'ACCOUNT DELETED');
        await older.set(id, { isDeleted: true, deletedAt: new Date(), hasLoggedIn: false, purge: {} });
      },
      restore: async (id: string) => {
        await older.entry(id, 'ACCOUNT RESTORED');
        await older.set(id, { isDeleted: false, role: 'member', 'purge.restoredAt': Date.now() }, { deletedAt: '' });
      },
      switchOff: async (id: string) => {
        await older.entry(id, 'ACCOUNT DISABLED');
        await older.set(id, { isDisabled: true });
      },
      switchOn: async (id: string) => {
        await older.entry(id, 'ACCOUNT ENABLED');
        await older.set(id, { isDisabled: false });
      },
      move: (id: string, email: string) => older.set(id, { email }),
    };
    const users = new MongoUserRepository();
    const used = new MongoUsedAddressRepository();
    const activities = new MongoActivityRepository();
    const org = (): string => new mongoose.Types.ObjectId().toString();
    const mail = (p: string): string => `${p}-${randomUUID().slice(0, 8)}@example.com`;
    const stored = async (id: string) => (await Users.collection.findOne({ _id: new mongoose.Types.ObjectId(id) }))!;
    const holdSeen = async (orgId: string, email: string) => (await users.findHolders(orgId, [email]))[0]?.hold;

    it('an account it makes is looked up: held at an address that was used, open at a new one, with no start in between', async () => {
      const o = org();
      const gone = await users.create(o, { email: mail('gone') });
      await users.markDeleted(o, gone._id);
      await users.deleteRemoved(o, gone._id);
      const [held, open] = [await older.create(o, gone.email), await older.create(o, mail('new'))];
      const openMail = (await stored(open)).email as string;
      expect([await holdSeen(o, gone.email), await holdSeen(o, openMail)]).to.deep.equal(['unchecked', 'unchecked']);
      await users.settleHolds(o, [held, open]);
      expect([await holdSeen(o, gone.email), await holdSeen(o, openMail)]).to.deep.equal(['full', null]);
    });

    it('an address it takes from an account is held for the next person, also before the next start', async () => {
      const o = org();
      const u = await users.create(o, { email: mail('first') });
      await older.move(u._id, mail('second'));
      expect(await holdSeen(o, (await stored(u._id)).email as string)).to.equal('unchecked');
      const next = await older.create(o, u.email);
      expect(await users.givenUpAmong(o, [u.email])).to.deep.equal([u.email]);
      expect(await users.givenUpAmong(org(), [u.email])).to.deep.equal([]);
      await users.settleHolds(o, [next]);
      expect(await holdSeen(o, u.email)).to.equal('full');
      await users.settleOlderWrites(o);
      expect(await used.usedAmong(o, [u.email])).to.deep.equal([u.email]);
    });

    it('an address it takes from an account counts as given up, also one stored with a blank character after it', async () => {
      const o = org();
      const address = mail('blank');
      const u = await users.create(o, { email: `${address}\u00a0` });
      expect(await users.givenUpAmong(o, [address])).to.deep.equal([]);
      await older.move(u._id, mail('second'));
      const next = await older.create(o, address);
      expect(await users.givenUpAmong(o, [address])).to.deep.equal([address]);
      await users.settleHolds(o, [next]);
      expect(await holdSeen(o, address)).to.equal('full');
    });

    it('a confirmation after it changed the address still remembers the one before', async () => {
      const o = org();
      const u = await users.create(o, { email: mail('first') });
      await users.suspend(o, u._id);
      await users.noteClosed(o, await users.prepareReturn(o, [u._id]));
      await users.reinstate(o, u._id);
      const to = mail('second');
      await older.move(u._id, to);
      expect(await users.liftHold(o, u._id, to, (await stored(u._id)).pushLife as string)).to.equal(true);
      expect([await holdSeen(o, to), await used.usedAmong(o, [u.email])]).to.deep.equal([null, [u.email]]);
    });

    it('whoever it removed or switched off gets a hold and a life at the next start, and comes back only once closed', async () => {
      const o = org();
      const [a, b] = [await users.create(o, { email: mail('a') }), await users.create(o, { email: mail('b') })];
      await older.remove(a._id);
      await older.switchOff(b._id);
      expect(await users.settleOlderWrites(o)).to.equal(2);
      expect((await used.usedAmong(o, [a.email, b.email])).sort()).to.deep.equal([a.email, b.email].sort());
      for (const id of [a._id, b._id]) {
        const row = await stored(id);
        expect(row.pushHold).to.equal('full');
        expect(row.pushLife).to.be.a('string');
      }
      expect(await users.restoreByEmails(o, [a.email])).to.deep.equal([]);
      expect(await users.reinstate(o, b._id)).to.equal(false);
      expect(await users.settleOlderWrites(o)).to.equal(0);
    });

    // The connectors service's close route, in front of a graph that is a set of rights. `down`: it answers 503.
    const graph = { right: new Set<string>(), down: false, meanwhile: async (): Promise<unknown> => undefined };
    let server: Server;
    let config: { connectorBackend: string; scopedJwtSecret: string };
    let had: boolean | null = true;
    before(async () => {
      server = createServer((req, res) => {
        let body = '';
        req.on('data', (d) => { body += String(d); });
        req.on('end', () => {
          void (async () => {
            if (!graph.down) (JSON.parse(body) as { userIds: string[] }).userIds.forEach((id) => graph.right.delete(id));
            await graph.meanwhile();
            res.writeHead(graph.down ? 503 : 200, { 'content-type': 'application/json' }).end('{}');
          })();
        });
      });
      await new Promise<void>((done) => { server.listen(0, '127.0.0.1', done); });
      config = { connectorBackend: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, scopedJwtSecret: 'secret' };
      addUpstreams({ connectors: [config.connectorBackend] });
    });
    after(() => new Promise((done) => { server.close(done); }));
    beforeEach(() => {
      [graph.right, graph.down, graph.meanwhile, had] = [new Set(), false, async () => undefined, true];
      setUserRepository(users);
      setOrgRepository({ hadCustomSource: async () => had, noteCustomSource: async () => { had = true; } } as never);
      setActivityRepository(activities);
      setUsedAddressRepository(used);
    });
    afterEach(() => {
      setUserRepository();
      setOrgRepository();
      setActivityRepository();
      setUsedAddressRepository();
    });

    /**
     * Who reads what a source gave the person: `right` is the right given to the account before it left. It opens something while the
     * account is on and the graph was not closed for it since. The same with a real graph and real reads:
     * backend/python/tests/integration/graph_db/test_custom_source_doors.py,
     * test_a_person_brought_back_unclosed_reads_nothing_from_before_once_the_graph_is_closed.
     */
    class World {
      readonly o = org();
      readonly address = mail('person');
      id = '';
      async start(): Promise<this> {
        this.id = (await users.create(this.o, { email: this.address }))._id;
        await users.settleHolds(this.o, [this.id]);
        graph.right.add(this.id);
        return this;
      }
      /** What runs every minute, and what runs every hour. */
      changes = (): Promise<number> => settleChanges(config, this.o);
      pass = async (): Promise<number> =>
        (await this.changes()) + (await users.settleOlderWrites(this.o)) + (await closeAfterReturn(config, this.o));
      leave = (who: string, how: string) =>
        who === 'older'
          ? (how === 'remove' ? older.remove(this.id) : older.switchOff(this.id))
          : (how === 'remove' ? users.markDeleted(this.o, this.id) : users.suspend(this.o, this.id));
      async comeBack(who: string, how: string): Promise<void> {
        if (who === 'older') return how === 'remove' ? older.restore(this.id) : older.switchOn(this.id);
        await closeBeforeReturn(config, this.o, [this.id]);
        const { email } = await stored(this.id);
        if (how === 'remove') expect(await users.restoreByEmails(this.o, [email as string])).to.have.length(1);
        else expect(await users.reinstate(this.o, this.id)).to.equal(true);
      }
      move = async (who: string, to: string): Promise<void> => {
        if (who === 'older') await older.move(this.id, to);
        else await users.updateProfile(this.o, this.id, { email: to });
      };
      reads = async (): Promise<boolean> => {
        const row = await stored(this.id);
        return row.isDeleted !== true && row.isDisabled !== true && graph.right.has(this.id);
      };
    }

    for (const how of ['remove', 'suspend'])
      for (const leaves of ['this', 'older'])
        for (const passed of [false, true])
          for (const returns of ['this', 'older'])
            for (const moves of ['nobody', 'this', 'older']) {
              const name = `${how} by ${leaves}, ${passed ? 'a pass, ' : ''}back by ${returns}, new address by ${moves}`;
              it(`${name}: nothing from before is readable after the next pass`, async () => {
                const w = await new World().start();
                expect(await w.reads()).to.equal(true);
                await w.leave(leaves, how);
                expect(await w.reads(), 'while away').to.equal(false);
                if (passed) await w.pass();
                await w.comeBack(returns, how);
                const to = mail('moved');
                let lifted = false;
                if (moves !== 'nobody') await w.move(moves, to);
                if (leaves === 'older' || returns === 'older') {
                  // Before any pass: no source gives the person anything, and nobody can lift the hold.
                  const now = (await stored(w.id)).email as string;
                  expect((await answerAddresses(w.o, [now]))[0]).to.include({ accountId: w.id, onHold: true });
                  // Its removal was looked at and this release closed the graph before the return: an administrator may lift that hold.
                  lifted = passed && returns === 'this';
                  for (const { address, seen } of await listHolds(w.o, [now]))
                    expect(await confirmHold(w.o, address, seen)).to.deep.equal(
                      lifted ? { accountId: w.id, lifted } : { accountId: null, lifted, checking: true });
                  if (lifted) expect(await w.reads(), 'after an administrator lifted the hold').to.equal(false);
                  // What runs every minute is enough.
                  await w.changes();
                  expect(await w.reads(), 'after the short pass').to.equal(false);
                }
                await w.pass();
                expect(await w.reads()).to.equal(false);
                expect((await stored(w.id)).pushHold ?? null).to.equal(lifted ? null : 'full');
                // whoever gets the address next is held, by an account of either release
                if (moves !== 'nobody') {
                  const next = [await older.create(w.o, w.address)];
                  await w.pass();
                  expect((await stored(next[0]!)).pushHold, 'the next person at the old address').to.equal('full');
                }
                expect(await w.pass(), 'a further pass finds nothing').to.equal(0);
                expect((await stored(w.id)).isDisabled === true, 'nobody is locked out').to.equal(false);
              });
            }

    it('in every order, whenever a confirmation lifts a hold, nothing from before is readable', async () => {
      const lifts: string[] = [];
      const open: string[] = [];
      for (const how of ['remove', 'suspend'])
        for (const leaves of ['this', 'older'])
          for (const passed of [false, true])
            for (const returns of ['this', 'older'])
              for (const moves of ['nobody', 'this', 'older'])
                for (const moment of ['at once', 'after the short pass', 'after every pass']) {
                  const w = await new World().start();
                  await w.leave(leaves, how);
                  if (passed) await w.pass();
                  await w.comeBack(returns, how);
                  if (moves !== 'nobody') await w.move(moves, mail('moved'));
                  if (moment === 'after the short pass') await w.changes();
                  if (moment === 'after every pass') await w.pass();
                  const now = (await stored(w.id)).email as string;
                  const [hold] = await listHolds(w.o, [now]);
                  if (!hold) continue;
                  await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(w.id) }, { $set: { pushHold: 'unchecked' } });
                  const name = `${how} by ${leaves}, ${passed ? 'a pass, ' : ''}back by ${returns}, moved by ${moves}, ${moment}`;
                  for (let i = 0; i < 2; i++)
                    if ((await confirmHold(w.o, now, hold.seen)).lifted) {
                      lifts.push(name);
                      if (await w.reads()) open.push(name);
                    }
                }
      console.log(`LIFTS ${lifts.length} OPEN ${open.length}`);
      expect(open).to.deep.equal([]);
      expect(lifts.length).to.be.greaterThan(40);
    });

    it('a confirmed account that it removes and brings back around a pass reads nothing from before', async () => {
      const w = await new World().start();
      await w.leave('this', 'remove');
      await w.comeBack('this', 'remove');
      expect(await users.liftHold(w.o, w.id, w.address, (await stored(w.id)).pushLife as string)).to.equal(true);
      graph.right.add(w.id); // a source gives it something again
      await w.leave('older', 'remove');
      await w.pass();
      expect(await used.usedAmong(w.o, [w.address])).to.deep.equal([w.address]);
      await w.comeBack('older', 'remove');
      await w.pass();
      expect(await w.reads()).to.equal(false);
    });

    it('where no custom source ever was, an account it brings back stays on', async () => {
      const w = await new World().start();
      await w.leave('this', 'remove');
      await w.comeBack('older', 'remove');
      had = false;
      graph.down = true; // nobody asks it
      expect(await w.pass(), 'its entry, and the account').to.equal(2);
      const row = await stored(w.id);
      expect([row.isDisabled === true, row.pushClosedLife === row.pushLife]).to.deep.equal([false, true]);
      expect(await w.pass()).to.equal(0);
    });

    it('while the graph does not answer, nothing is written and the next pass closes it', async () => {
      const w = await new World().start();
      await w.leave('this', 'remove');
      await w.comeBack('older', 'remove');
      const before = await stored(w.id);
      graph.down = true;
      let error: unknown;
      await w.pass().catch((e: unknown) => { error = e; });
      expect(error).to.be.instanceOf(Error);
      expect(await stored(w.id)).to.deep.equal(before);
      graph.down = false;
      expect(await w.pass()).to.equal(1);
      expect([await w.reads(), (await stored(w.id)).pushHold]).to.deep.equal([false, 'full']);
    });

    for (const who of ['this', 'older'])
      it(`removed again by ${who} while the graph is being closed: not noted as closed, so the return closes it`, async () => {
        const w = await new World().start();
        await w.leave('this', 'remove');
        await w.comeBack('older', 'remove');
        graph.meanwhile = () => w.leave(who, 'remove') as Promise<unknown>;
        await w.pass().then(() => expect.fail('settled'), () => undefined);
        graph.meanwhile = async () => undefined;
        const row = await stored(w.id);
        expect([row.isDeleted, row.pushClosedLife === row.pushLife]).to.deep.equal([true, false]);
        graph.right.add(w.id);
        await w.comeBack('this', 'remove');
        expect(await w.reads()).to.equal(false);
      });

    it('a hold is not lifted while the graph is not closed for the life, and is once it is', async () => {
      const w = await new World().start();
      await w.leave('this', 'remove');
      await older.set(w.id, { isDeleted: false }, { deletedAt: '' });
      const life = (await stored(w.id)).pushLife as string;
      expect(await users.liftHold(w.o, w.id, w.address, life)).to.equal(false);
      await w.pass();
      expect(await users.liftHold(w.o, w.id, w.address, life)).to.equal(true);
    });

    it('a removal that failed after its entry was stored leaves the person on hold, to be confirmed after the pass', async () => {
      const w = await new World().start();
      await older.entry(w.id, 'ACCOUNT DELETED');
      expect(await w.changes()).to.equal(1);
      expect([await w.reads(), (await stored(w.id)).pushHold]).to.deep.equal([false, 'full']);
      const [hold] = await listHolds(w.o, [w.address]);
      expect(await confirmHold(w.o, w.address, hold!.seen)).to.deep.equal({ accountId: w.id, lifted: true });
      expect(await w.pass()).to.equal(0);
    });

    it('a pass between the entry and the write: the change is closed all the same', async () => {
      const w = await new World().start();
      await older.entry(w.id, 'ACCOUNT DELETED');
      await w.changes();
      graph.right.add(w.id); // as if something had been given to it since
      await older.set(w.id, { isDeleted: true });
      await older.entry(w.id, 'ACCOUNT RESTORED');
      expect(await w.changes(), 'still off: its return is waited for').to.equal(0);
      await older.set(w.id, { isDeleted: false });
      expect(await w.changes()).to.equal(1);
      expect([await w.reads(), await w.pass()]).to.deep.equal([false, 0]);
    });

    it('entries of this release carry the mark from the insert on, one by one and in groups, and are nobody\'s to look at', async () => {
      const o = org();
      const userId = new mongoose.Types.ObjectId().toString();
      const types = ['ACCOUNT DELETED', 'ACCOUNT DISABLED', 'ACCOUNT ENABLED', 'ACCOUNT RESTORED', 'LOGIN'];
      const entry = (activityType: string) => ({ activityType, userId, orgId: o, email: 'a@example.com', ipAddress: '127.0.0.1' });
      for (const t of types) await activities.record(entry(t));
      await activities.recordMany(types.map(entry));
      const rows = await UserActivities.collection.find({ orgId: new mongoose.Types.ObjectId(o) }).toArray();
      expect(rows.map((r) => [r.activityType, r.holdsDone])).to.deep.equal([...types, ...types].map((t) => [t, t === 'LOGIN' ? undefined : true]));
      expect(await activities.openChanges(o, null, 10)).to.deep.equal([]);
    });

    for (const [mark, onHold] of [[false, false], [null, true]] as const)
      it(`before the first custom source, ${mark === null ? 'not known whether there was one: a change stays open and the person on hold' : 'certainly the first: earlier changes are history'}`, async () => {
        const w = await new World().start();
        await w.leave('older', 'remove');
        await w.comeBack('older', 'remove');
        had = mark;
        expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ accountId: w.id, onHold });
        expect([had, (await activities.openChanges(w.o, null, 10)).length > 0]).to.deep.equal([true, onHold]);
        await w.pass();
        expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ onHold });
        expect(await activities.openChanges(w.o, null, 10)).to.deep.equal([]);
      });

    it('in a store restored from a backup, not knowing whether there was a custom source: what it removed and brought back is closed', async () => {
      const w = await new World().start();
      had = null;
      await w.leave('older', 'remove');
      await w.comeBack('older', 'remove');
      await w.changes();
      expect(await w.reads(), 'after the short pass').to.equal(false);
      await w.pass();
      expect([await w.reads(), (await stored(w.id)).pushHold]).to.deep.equal([false, 'full']);
      expect(await activities.openChanges(w.o, null, 10)).to.deep.equal([]);
    });

    it('an entry of an erased account does not outlast the pass; those of others stay, marked', async () => {
      const [w, there, removed] = [await new World().start(), await new World().start(), await new World().start()];
      const service = { _id: await older.create(w.o, mail('robot'), { kind: 'service', role: undefined }) };
      for (const id of [there.id, removed.id]) await older.set(id, { orgId: new mongoose.Types.ObjectId(w.o) });
      await older.set(removed.id, { isDeleted: true, deletedAt: new Date() });
      for (const id of [w.id, there.id, removed.id, service._id]) await older.entry(id, 'ACCOUNT DELETED');
      await UserActivities.collection.updateMany({ userId: { $in: [w.id, there.id, removed.id, service._id].map((id) => new mongoose.Types.ObjectId(id)) } }, { $set: { orgId: new mongoose.Types.ObjectId(w.o) } });
      await Users.collection.deleteOne({ _id: new mongoose.Types.ObjectId(w.id) });
      await w.changes();
      const left = await UserActivities.collection.find({ orgId: new mongoose.Types.ObjectId(w.o) }).toArray();
      expect(left.map((r) => String(r.userId)).sort()).to.deep.equal([there.id, removed.id, service._id].sort());
    });

    it('two processes look at the same changes at once and leave what one leaves', async () => {
      const w = await new World().start();
      await w.leave('older', 'remove');
      await w.comeBack('older', 'remove');
      const both = await Promise.allSettled([w.changes(), w.changes()]);
      await w.changes(); // one of the two may have seen the other's write as a change
      expect(both.some((r) => r.status === 'fulfilled')).to.equal(true);
      expect([await w.reads(), (await stored(w.id)).pushHold, await w.pass()]).to.deep.equal([false, 'full', 0]);
    });

    it('neither the erase of a person nor the retention removes a change that nobody has looked at', async () => {
      const w = await new World().start();
      await older.entry(w.id, 'ACCOUNT RESTORED');
      await activities.record({ activityType: 'LOGIN', userId: w.id, orgId: w.o, ipAddress: '127.0.0.1' });
      const old = { cutoff: new Date(Date.now() + 1000), limit: 10 };
      expect((await activities.pageOlderThan(w.o, old)).map((r) => [r.activityType, r.unsettled])).to.deep.equal([['ACCOUNT RESTORED', true], ['LOGIN', undefined]]);
      expect(await activities.deleteForUser(w.o, w.id)).to.equal(1);
      expect(await activities.openChanges(w.o, null, 10)).to.have.length(1);
      await w.changes();
      expect(await activities.deleteForUser(w.o, w.id)).to.equal(1);
    });

    it('when nothing changed, the short pass reads one index and no account', async () => {
      await UserActivities.createIndexes();
      const o = org();
      const orgId = new mongoose.Types.ObjectId(o);
      const at = new Date();
      await UserActivities.collection.insertMany(Array.from({ length: 3000 }, (_, i) => ({
        orgId, userId: new mongoose.Types.ObjectId(), activityType: i % 3 ? 'LOGIN' : 'ACCOUNT RESTORED', ...(i % 3 ? {} : { holdsDone: true }),
        ipAddress: '127.0.0.1', isDeleted: false, createdAt: at, updatedAt: at,
      })) as never);
      const asked: Array<{ collection: string; filter: Record<string, unknown> }> = [];
      mongoose.set('debug', (collection: string, _method: string, filter: Record<string, unknown>) => { asked.push({ collection, filter }); });
      try {
        await activities.nextOrgWithChanges(null);
        expect(await settleChanges(config, o)).to.equal(0);
      } finally {
        mongoose.set('debug', false);
      }
      expect(asked.map((a) => a.collection)).to.deep.equal(['userActivities', 'userActivities']);
      for (const { filter } of asked) {
        const { executionStats: stats, queryPlanner } = await UserActivities.collection.find(filter).sort(filter.orgId instanceof mongoose.Types.ObjectId ? { _id: 1 } : { orgId: 1 }).explain('executionStats') as any;
        expect(JSON.stringify(queryPlanner.winningPlan)).to.include('account_change_without_holds').and.not.include('COLLSCAN').and.not.include('"SORT"');
        // The entries of other tests that were left open are read; the 3000 of this one are not.
        expect(stats.totalKeysExamined, JSON.stringify(filter)).to.be.lessThan(500);
      }
    });

    for (const maker of ['this', 'older'])
      for (const passed of [false, true])
        it(`removed and erased by older with no pass between, ${passed ? 'a pass, ' : ''}and the address given to an account of ${maker}: it is held`, async () => {
          const w = await new World().start();
          expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ onHold: false, usedBefore: false });
          await w.leave('older', 'remove');
          await UserActivities.collection.deleteMany({ userId: new mongoose.Types.ObjectId(w.id) });
          await Users.collection.deleteOne({ _id: new mongoose.Types.ObjectId(w.id) });
          if (passed) await used.noteErased(w.o);
          expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ accountId: null, usedBefore: true });
          const next = maker === 'older' ? await older.create(w.o, w.address) : (await users.create(w.o, { email: w.address }))._id;
          expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ accountId: next, onHold: true, usedBefore: true });
          expect((await stored(next)).pushHold).to.equal('full');
        });

    it('a source that names an address gets the account stored with exactly it, never one stored with a blank character around it', async () => {
      const w = await new World().start();
      for (const blank of ['\u00a0', '\u3000', '\ufeff']) {
        const email = mail('exact');
        await users.create(w.o, { email: email + blank });
        expect((await answerAddresses(w.o, [email]))[0]).to.include({ accountId: null });
        const exact = await users.create(w.o, { email });
        for (const asked of [email, email + blank]) expect((await answerAddresses(w.o, [asked]))[0]).to.include({ accountId: exact._id });
      }
    });

    it('two questions about a new address at once remember one account, of the asking organisation only', async () => {
      const [w, other] = [await new World().start(), org()];
      await Promise.all([answerAddresses(w.o, [w.address]), answerAddresses(w.o, [w.address.toUpperCase()])]);
      expect(await UsedAddress.collection.countDocuments({ orgId: new mongoose.Types.ObjectId(w.o) })).to.equal(1);
      expect(await used.usedAmong(other, [w.address])).to.deep.equal([]);
      expect(await used.usedAmong(w.o, [w.address], undefined, new Map([[w.address, w.id]]))).to.deep.equal([]);
      expect((await answerAddresses(w.o, [w.address]))[0]).to.include({ onHold: false, usedBefore: false });
    });

    it('a directory suspension, a service account and an account created switched off are left as they are', async () => {
      const o = org();
      const [d, off] = [await users.create(o, { email: mail('dir') }), await users.create(o, { email: mail('off'), isDisabled: true })];
      await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(d._id) }, { $set: { isDisabled: true, pushHold: 'directory:scim:ext-1' } });
      const bot = await older.create(o, mail('bot'), { kind: 'service' });
      const before = [await stored(d._id), await stored(off._id), await stored(bot)];
      expect(await users.settleOlderWrites(o)).to.equal(0);
      expect([await stored(d._id), await stored(off._id), await stored(bot)]).to.deep.equal(before);
    });

    it('people it removed are held in groups, however many there are', async () => {
      const o = org();
      const mails = Array.from({ length: 1200 }, (_, i) => mail(`g${i}`));
      await Users.collection.insertMany(mails.map((email, i) => ({
        orgId: new mongoose.Types.ObjectId(o), email, fullName: 'Gone', kind: 'human', role: 'member', slug: `g-${randomUUID()}`,
        isDeleted: i % 2 === 0, isDisabled: i % 2 === 1, createdAt: new Date(), updatedAt: new Date(), __v: 0,
      })) as never);
      let commands = 0;
      mongoose.set('debug', () => { commands++; });
      try {
        expect(await users.settleOlderWrites(o)).to.equal(1200);
        // three groups: the addresses and the accounts, beside the cursor
        expect(commands).to.be.at.most(7);
      } finally {
        mongoose.set('debug', false);
      }
      expect(await used.usedAmong(o, mails)).to.have.length(1200);
      const rows = await Users.collection.find({ orgId: new mongoose.Types.ObjectId(o) }).toArray();
      expect(rows.every((r) => r.pushHold === 'full' && r.pushAddress === r.email)).to.equal(true);
      expect(new Set(rows.map((r) => r.pushLife)).size, 'a life of its own for each').to.equal(1200);
      expect(await users.settleOlderWrites(o)).to.equal(0);
    });

    it('two passes at once, of two processes, leave what one leaves', async () => {
      const o = org();
      const on = await Promise.all(Array.from({ length: 40 }, (_, i) => older.create(o, mail(`on${i}`))));
      const off = await Promise.all(Array.from({ length: 40 }, (_, i) => older.create(o, mail(`off${i}`), { isDeleted: true })));
      const taken = await users.create(o, { email: mail('taken') });
      await older.move(taken._id, mail('moved'));
      on.push(await older.create(o, taken.email));
      await Promise.all([users.settleOlderWrites(o), new MongoUserRepository().settleOlderWrites(o)]);
      const holds = async (ids: string[]) => (await Promise.all(ids.map(stored))).map((r) => r.pushHold ?? null);
      expect(await holds(on)).to.deep.equal([...Array<null>(40).fill(null), 'full']);
      expect(await holds(off)).to.deep.equal(Array<string>(40).fill('full'));
      expect(await users.settleOlderWrites(o)).to.equal(0);
    });

    // Runs `change` after the pass has read the accounts and before it writes them.
    const between = async (o: string, change: () => Promise<unknown>, pass: () => Promise<unknown> = () => users.settleOlderWrites(o)): Promise<void> => {
      const write = Users.bulkWrite.bind(Users) as (...args: unknown[]) => Promise<unknown>;
      let changed = 0;
      const stub = sinon.stub(Users, 'bulkWrite').callsFake((async (...args: unknown[]) => {
        if (changed++ === 0) await change();
        return write(...args);
      }) as never);
      try {
        await pass();
      } finally {
        stub.restore();
      }
      expect(changed, 'the pass wrote').to.be.greaterThan(0);
    };

    it('an address that goes away and comes back between read and write is looked up again', async () => {
      const o = org();
      const u = await users.create(o, { email: mail('round') });
      await Users.collection.updateOne({ _id: new mongoose.Types.ObjectId(u._id) }, { $set: { pushHold: 'unchecked' } });
      await between(o, async () => {
        const lookup = sinon.stub(MongoUsedAddressRepository.prototype, 'usedAmong').rejects(new Error('no answer'));
        try {
          await users.changeEmail(u._id, mail('away'));
          await users.changeEmail(u._id, u.email);
        } finally {
          lookup.restore();
        }
      }, () => users.settleHolds(o, [u._id]));
      expect(await stored(u._id)).to.include({ email: u.email, pushAddress: u.email, pushHold: 'unchecked' });
      await users.settleHolds(o, [u._id]);
      expect((await stored(u._id)).pushHold).to.equal('full');
    });

    it('an address that starts with a dollar sign is looked up and changed like any other', async () => {
      const o = org();
      const u = await users.create(o, { email: `$${mail('email')}` });
      expect((await stored(u._id)).pushHold).to.equal(undefined);
      const next = `$${mail('next')}`;
      expect((await users.changeEmail(u._id, next))?.email).to.equal(next);
      expect(await stored(u._id)).to.include({ email: next, pushAddress: next }).and.not.have.property('pushHold');
      expect(await used.usedAmong(o, [u.email, next])).to.deep.equal([u.email]);
    });

    it('an address that is noted for an account with another one now is a used one after the pass, and one it still has is not', async () => {
      const [o, other] = [org(), org()];
      const [gave, keeps] = [mail('gave'), mail('keeps')];
      const [a, b] = [await older.create(o, gave), await older.create(o, keeps)];
      await used.noteHolders(o, new Map([[gave, a], [keeps, b]]));
      await older.move(a, mail('taken'));
      await used.noteErased(other);
      expect(await UsedAddress.collection.countDocuments({ orgId: new mongoose.Types.ObjectId(o), accountId: { $exists: true } })).to.equal(2);
      await used.noteErased(o);
      expect(await used.usedAmong(o, [gave, keeps], undefined, new Map([[gave, a], [keeps, b]]))).to.deep.equal([gave]);
    });

    it('an account switched on between read and write is not switched to a removed one, and is held at the next pass', async () => {
      const o = org();
      const id = await older.create(o, mail('back'), { isDeleted: true });
      await between(o, () => older.restore(id));
      expect(await stored(id)).to.not.have.any.keys('pushHold', 'pushLife', 'pushAddress');
      await users.settleOlderWrites(o);
      expect(await holdSeen(o, (await stored(id)).email as string)).to.equal('full');
    });

    it('an account removed between read and write keeps the hold of its removal, whichever release removed it', async () => {
      const o = org();
      const [here, there] = [await older.create(o, mail('here')), await older.create(o, mail('there'))];
      await between(o, async () => {
        await users.markDeleted(o, here);
        await older.remove(there);
      });
      const [a, b] = [await stored(here), await stored(there)];
      expect([a.pushHold, typeof a.pushLife, b.pushHold]).to.deep.equal(['full', 'string', undefined]);
      await users.settleOlderWrites(o);
      expect((await stored(here)).pushLife).to.equal(a.pushLife);
      expect((await stored(there)).pushHold).to.equal('full');
      expect(await used.usedAmong(o, [b.email as string])).to.deep.equal([b.email]);
    });

    it('an account it removes after an earlier return was closed gets a new life', async () => {
      const o = org();
      const u = await users.create(o, { email: mail('twice') });
      await users.markDeleted(o, u._id);
      await users.noteClosed(o, await users.prepareReturn(o, [u._id]));
      await users.restoreByEmails(o, [u.email]);
      const life = (await stored(u._id)).pushLife as string;
      expect(await users.liftHold(o, u._id, u.email, life)).to.equal(true);
      await older.remove(u._id);
      expect(await users.settleOlderWrites(o)).to.equal(1);
      expect((await stored(u._id)).pushLife).to.be.a('string').and.not.equal(life);
    });

    it('the first start opens nobody and holds nobody who was there, writes each account once, and never again', async () => {
      const [o, other] = [org(), org()];
      const ids = await Promise.all(Array.from({ length: 1200 }, (_, i) => older.create(o, mail(`p${i}`))));
      const theirs = await older.create(other, mail('theirs'));
      let commands = 0;
      const count = (): void => { commands++; };
      mongoose.set('debug', count);
      try {
        expect(await users.settleOlderWrites(o)).to.equal(1200);
        // three batches: a read of the accounts, both looks for used addresses and one write each, beside the cursor
        expect(commands).to.be.at.most(20);
        commands = 0;
        expect(await users.settleOlderWrites(o)).to.equal(0);
        expect(commands).to.be.at.most(1);
      } finally {
        mongoose.set('debug', false);
      }
      const rows = await Users.collection.find({ _id: { $in: ids.map((i) => new mongoose.Types.ObjectId(i)) } }).toArray();
      expect(rows.every((r) => r.pushHold === undefined && r.pushAddress === r.email)).to.equal(true);
      expect(await stored(theirs)).to.not.have.property('pushAddress');
    });
  });

  it('markDeleted removes a person who holds a reserved service-account address from before that rule', async () => {
    const org = await Org.create({
      registeredName: 'Legacy Org',
      domain: `${randomUUID().slice(0, 8)}.example.com`,
      contactEmail: `owner-${randomUUID().slice(0, 8)}@example.com`,
      accountType: 'business',
      onBoardingStatus: 'configured',
    });
    // Written past the schema, as such rows were: the rule now refuses to create them.
    const { insertedId } = await Users.collection.insertOne({
      orgId: org._id,
      email: `svc-legacy-${randomUUID().slice(0, 8)}@service.pipeshub.internal`,
      fullName: 'Invited Before The Rule',
      slug: `user-legacy-${randomUUID().slice(0, 8)}`,
      role: 'member',
      isDeleted: false,
    });
    const removed = await new MongoUserRepository().markDeleted(String(org._id), String(insertedId), { onlyMember: true });
    expect(removed).to.include({ isDeleted: true });
  });

  it('markDeleted with onlyMember matches a row removed before the role backfill (no role: a member), so a retried delete finishes', async () => {
    const org = await Org.create({
      registeredName: 'Legacy Org',
      domain: `${randomUUID().slice(0, 8)}.example.com`,
      contactEmail: `owner-${randomUUID().slice(0, 8)}@example.com`,
      accountType: 'business',
      onBoardingStatus: 'configured',
    });
    // The role migration backfilled live rows only, so a person removed before it has no role field.
    const { insertedId } = await Users.collection.insertOne({
      orgId: org._id,
      email: `legacy-${randomUUID().slice(0, 8)}@example.com`,
      fullName: 'Removed Before The Backfill',
      slug: `user-legacy-${randomUUID().slice(0, 8)}`,
      isDeleted: true,
    });
    const users = new MongoUserRepository();
    expect((await users.getAny(String(org._id), String(insertedId)))?.role).to.equal('member');
    const removed = await users.markDeleted(String(org._id), String(insertedId), { signedOut: true, onlyMember: true });
    expect(removed).to.include({ isDeleted: true, hasLoggedIn: false });
  });

  it('oldestOrgId reads one organisation, not all of them', async () => {
    await Org.create({
      registeredName: 'Oldest Org',
      domain: `${randomUUID().slice(0, 8)}.example.com`,
      contactEmail: `owner-${randomUUID().slice(0, 8)}@example.com`,
      accountType: 'business',
      onBoardingStatus: 'configured',
    });
    const find = sinon.spy(Org, 'find');
    const findOne = sinon.spy(Org, 'findOne');
    try {
      expect(await new MongoIdentityPort().oldestOrgId()).to.be.a('string');
      expect(find.called).to.equal(false);
      expect(findOne.calledOnce).to.equal(true);
    } finally {
      find.restore();
      findOne.restore();
    }
  });

  it('the start-up rewrite reads an organisation\'s entries through the org_session_ending_scan index, in person order, without a sort stage', async () => {
    const org = new mongoose.Types.ObjectId();
    const user = new mongoose.Types.ObjectId();
    await UserActivities.create({ orgId: org, userId: user, activityType: 'LOGOUT', ipAddress: 'ip' });
    const plan = await UserActivities.collection
      .find({ orgId: org, isDeleted: false, activityType: { $in: ['LOGOUT'] }, createdAt: { $gte: new Date(0) }, userId: { $ne: null } })
      .sort({ userId: 1, createdAt: -1, _id: -1 })
      .explain('queryPlanner');
    // only the plan that was chosen counts: a rejected plan may well sort
    const winning = (plan as { queryPlanner: { winningPlan: unknown } }).queryPlanner.winningPlan;
    const stages: string[] = [];
    const walk = (node: unknown): void => {
      if (node === null || typeof node !== 'object') return;
      const n = node as { stage?: string; indexName?: string; inputStage?: unknown; inputStages?: unknown[]; queryPlan?: unknown };
      if (typeof n.stage === 'string') stages.push(n.stage);
      if (typeof n.indexName === 'string') stages.push(`index:${n.indexName}`);
      walk(n.inputStage);
      walk(n.queryPlan);
      for (const child of n.inputStages ?? []) walk(child);
    };
    walk(winning);
    expect(stages).to.include('index:org_session_ending_scan');
    expect(stages).to.not.include('SORT');
  });
});
