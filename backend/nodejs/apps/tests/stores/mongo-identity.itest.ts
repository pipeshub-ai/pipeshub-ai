/**
 * Identity repositories against a real MongoDB, as a replica set and as a single server.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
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
import { MissingOrgContext } from '../../src/libs/context/orgContext';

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
    for (const m of [Users, UserGroups, Org, UserCredentials, UserActivities, OrgAuthConfig, UsedPasswordResetLink, UserDisplayPicture]) {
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

  // PostgreSQL's unit of work refuses a call with no org bound; these MongoDB calls do too, rather than reading every org.
  describe('calls that name only an account, with no org bound', () => {
    const users = new MongoUserRepository();
    const port = new MongoIdentityPort();
    const id = new mongoose.Types.ObjectId().toString();
    for (const [name, call] of [
      ['getAccountState', () => users.getAccountState(id)],
      ['getAnyById', () => users.getAnyById(id)],
      ['getContact', () => users.getContact(id)],
      ['listFieldsByIds', () => users.listFieldsByIds([id], ['_id'])],
      ['listLiveFieldsByIds', () => users.listLiveFieldsByIds([id], ['_id'])],
      ['deleteById', () => users.deleteById(id)],
      ['changeEmail', () => users.changeEmail(id, 'x@example.com')],
      ['correctEmail', () => users.correctEmail(id, 'x@example.com')],
      ['finishServiceAccountRestore', () => users.finishServiceAccountRestore(id, 'op')],
      ['abortServiceAccountRestore', () => users.abortServiceAccountRestore(id, 'op')],
      ['clearPassword', () => port.clearPassword(id, 'x@example.com')],
      ['deleteForUser', () => port.deleteForUser(id, 'x@example.com')],
      ['discardForUser', () => port.discardForUser(id, 'x@example.com')],
    ] as const) {
      it(`${name} throws MissingOrgContext`, async () => {
        let thrown: unknown;
        await (async () => call())().catch((e: unknown) => {
          thrown = e;
        });
        expect(thrown).to.be.instanceOf(MissingOrgContext);
      });
    }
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
