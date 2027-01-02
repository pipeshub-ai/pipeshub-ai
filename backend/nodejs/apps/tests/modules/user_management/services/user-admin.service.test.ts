import 'reflect-metadata';
import { stubHoldStore } from '../../../helpers/hold-store-stubs';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import {
  normalizeUserRole,
  resolveOptionalUserRole,
  toDisplayUserRole,
  getActiveUserOrgRole,
  getActiveUserOrgStanding,
  isUserOrgAdmin,
  findOrgAdminUserIds,
  assertCanDemoteAdmin,
  assertCanPromoteAdmin,
  saveUserEnsuringOrgRetainsAdmin,
  saveUserEnsuringAdminCap,
  createUserEnsuringAdminCap,
  MAX_ORG_ADMINS_MESSAGE,
} from '../../../../src/modules/user_management/services/user-admin.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { UserGroups } from '../../../../src/modules/user_management/schema/userGroup.schema';
import { refusalReason } from '../../../../src/libs/services/audit';
import * as userRepo from '../../../../src/libs/repositories/user';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors';
import { Logger } from '../../../../src/libs/services/logger.service';

function stubUsersFindOne(role: 'admin' | 'member' | null | undefined) {
  const doc =
    role === undefined
      ? null
      : role === null
        ? {}
        : { role };
  return sinon.stub(Users, 'findOne').returns({
    select: sinon.stub().returns({
      lean: sinon.stub().resolves(doc),
    }),
  } as any);
}

/**
 * Like stubUsersFindOne, but for a record that is a machine identity.
 *
 * Hands back the `select` stub so a test can also check what was asked for.
 * This mock answers with `kind` whatever the projection says, so without that
 * check the clamp could stop working in production — `kind` dropped from the
 * projection, so always undefined, so never clamped — while these tests stay
 * green.
 */
function stubServiceAccountFindOne(role: 'admin' | 'member') {
  const select = sinon.stub().returns({
    lean: sinon.stub().resolves({ role, kind: 'service' }),
  });
  sinon.stub(Users, 'findOne').returns({ select } as any);
  return { select };
}

/** The fields the clamp needs the repository to have asked for. */
function expectProjectionCarriesKind(select: sinon.SinonStub): void {
  expect(select.calledOnce).to.equal(true);
  const projection = String(select.firstCall.args[0] ?? '');
  expect(projection, 'the role lookup must select kind').to.contain('kind');
  expect(projection, 'the role lookup must still select role').to.contain('role');
}

describe('user-admin.service', () => {
  const userId = new mongoose.Types.ObjectId().toString();
  const orgId = new mongoose.Types.ObjectId().toString();
  /** What the lease's confirm answers: false once it expired under the change. */
  let leaseHeld = true;

  beforeEach(() => {
    // The model-stubbed cases below exercise the checks; the lease has its own tests.
    leaseHeld = true;
    stubHoldStore();
    // No server without transactions holds the organization's lease; the refusal itself is tested on a real store.
    sinon.stub(Org, 'exists').returns({ session: () => Promise.resolve(null) } as never);
    sinon.stub(MongoUserRepository.prototype, 'withAdminLease').callsFake((_orgId, fn) => fn({ confirm: async () => leaseHeld }));
  });

  afterEach(() => {
    sinon.restore();
  });

  describe('normalizeUserRole', () => {
    it('returns admin for Admin / ADMIN / admin with whitespace', () => {
      expect(normalizeUserRole('admin')).to.equal('admin');
      expect(normalizeUserRole('Admin')).to.equal('admin');
      expect(normalizeUserRole('  ADMIN  ')).to.equal('admin');
    });

    it('returns member for Member / MEMBER / member', () => {
      expect(normalizeUserRole('member')).to.equal('member');
      expect(normalizeUserRole('Member')).to.equal('member');
      expect(normalizeUserRole('MEMBER')).to.equal('member');
    });

    it('returns null for empty or unsupported values', () => {
      expect(normalizeUserRole(null)).to.equal(null);
      expect(normalizeUserRole(undefined)).to.equal(null);
      expect(normalizeUserRole('')).to.equal(null);
      expect(normalizeUserRole('guest')).to.equal(null);
      expect(normalizeUserRole('owner')).to.equal(null);
    });
  });

  describe('resolveOptionalUserRole', () => {
    it('defaults to member when role is absent or blank', () => {
      expect(resolveOptionalUserRole(undefined)).to.equal('member');
      expect(resolveOptionalUserRole(null)).to.equal('member');
      expect(resolveOptionalUserRole('')).to.equal('member');
      expect(resolveOptionalUserRole('   ')).to.equal('member');
    });

    it('returns normalized admin / member when valid', () => {
      expect(resolveOptionalUserRole('Admin')).to.equal('admin');
      expect(resolveOptionalUserRole('member')).to.equal('member');
    });

    it('throws BadRequestError for invalid supplied roles', () => {
      try {
        resolveOptionalUserRole('admn');
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal('Invalid role. Must be admin or member');
      }
    });
  });

  describe('toDisplayUserRole', () => {
    it('maps admin variants to Admin', () => {
      expect(toDisplayUserRole('admin')).to.equal('Admin');
      expect(toDisplayUserRole('Admin')).to.equal('Admin');
    });

    it('maps everything else to Member', () => {
      expect(toDisplayUserRole('member')).to.equal('Member');
      expect(toDisplayUserRole(undefined)).to.equal('Member');
      expect(toDisplayUserRole(null)).to.equal('Member');
      expect(toDisplayUserRole('unknown')).to.equal('Member');
    });
  });

  describe('isUserOrgAdmin', () => {
    it('returns true when user.role is admin', async () => {
      stubUsersFindOne('admin');
      const groupsStub = sinon.stub(UserGroups, 'find');

      const result = await isUserOrgAdmin(userId, orgId);

      expect(result).to.equal(true);
      expect(groupsStub.called).to.equal(false);
    });

    it('returns false when user.role is member without querying groups', async () => {
      stubUsersFindOne('member');
      const groupsStub = sinon.stub(UserGroups, 'find');

      const result = await isUserOrgAdmin(userId, orgId);

      expect(result).to.equal(false);
      expect(groupsStub.called).to.equal(false);
    });

    it('returns false when role is unset', async () => {
      stubUsersFindOne(null);
      const groupsStub = sinon.stub(UserGroups, 'find');

      const result = await isUserOrgAdmin(userId, orgId);

      expect(result).to.equal(false);
      expect(groupsStub.called).to.equal(false);
    });

    it('returns false for missing/deleted users without querying groups', async () => {
      stubUsersFindOne(undefined);
      const groupsStub = sinon.stub(UserGroups, 'find');

      const result = await isUserOrgAdmin(userId, orgId);

      expect(result).to.equal(false);
      expect(groupsStub.called).to.equal(false);
    });

    it('queries Users with the expected filter', async () => {
      const findOneStub = stubUsersFindOne('admin');

      await isUserOrgAdmin(userId, orgId);

      expect(findOneStub.calledOnce).to.equal(true);
      expect(findOneStub.firstCall.args[0]).to.deep.equal({
        _id: userId,
        orgId,
        isDeleted: { $ne: true },
      });
    });

    it('returns false for invalid ObjectIds without querying', async () => {
      const findOneStub = sinon.stub(Users, 'findOne');

      const result = await isUserOrgAdmin('not-an-id', orgId);

      expect(result).to.equal(false);
      expect(findOneStub.called).to.equal(false);
    });
  });

  describe('isUserOrgAdmin with a service account', () => {
    it('refuses, even when the stored role is admin', async () => {
      const { select } = stubServiceAccountFindOne('admin');
      expect(await isUserOrgAdmin(userId, orgId)).to.equal(false);
      expectProjectionCarriesKind(select);
    });
  });

  describe('getActiveUserOrgRole', () => {
    it('returns admin for an active admin', async () => {
      stubUsersFindOne('admin');
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal('admin');
    });

    it('returns member for an active member', async () => {
      stubUsersFindOne('member');
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal('member');
    });

    it('returns member when the stored role is unset', async () => {
      stubUsersFindOne(null);
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal('member');
    });

    it('returns null for a missing or deleted user', async () => {
      stubUsersFindOne(undefined);
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal(null);
    });

    /**
     * A service account reads as a member whatever its record says.
     *
     * The schema refuses it the admin role on every write path, so a record
     * like this should not exist. These hold the clamp in place anyway: the
     * two sibling queries in the repository already drop service accounts,
     * and this one cannot, because the same lookup answers
     * `GET /api/v1/users/me/role` for the service account itself.
     */
    it('reads a service account as a member even if its record says admin', async () => {
      const { select } = stubServiceAccountFindOne('admin');
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal('member');
      expectProjectionCarriesKind(select);
    });

    it('still answers for a service account rather than refusing it', async () => {
      // Filtering service accounts out of this query would return null here,
      // and the route turns null into "User not found, please login again" —
      // signing out every service account that asks what it is.
      const { select } = stubServiceAccountFindOne('member');
      expect(await getActiveUserOrgRole(userId, orgId)).to.equal('member');
      expectProjectionCarriesKind(select);
    });

    it('names the kind of account beside the role', async () => {
      stubServiceAccountFindOne('admin');
      expect(await getActiveUserOrgStanding(userId, orgId)).to.deep.equal({ role: 'member', kind: 'service' });
      sinon.restore();
      stubUsersFindOne('admin');
      expect(await getActiveUserOrgStanding(userId, orgId)).to.deep.equal({ role: 'admin', kind: 'person' });
    });

    it('returns null for invalid ObjectIds without querying', async () => {
      const findOneStub = sinon.stub(Users, 'findOne');

      expect(await getActiveUserOrgRole(userId, 'not-an-id')).to.equal(null);
      expect(findOneStub.called).to.equal(false);
    });

    it('only considers active users of the org', async () => {
      const findOneStub = stubUsersFindOne('admin');

      await getActiveUserOrgRole(userId, orgId);

      expect(findOneStub.firstCall.args[0]).to.deep.equal({
        _id: userId,
        orgId,
        isDeleted: { $ne: true },
      });
    });
  });

  describe('findOrgAdminUserIds', () => {
    it('returns admin user ids with the shared active-admin filter', async () => {
      const adminId = new mongoose.Types.ObjectId();
      const lean = sinon.stub().resolves([{ _id: adminId }]);
      const select = sinon.stub().returns({ lean });
      const findStub = sinon.stub(Users, 'find').returns({ select } as any);

      const result = await findOrgAdminUserIds(orgId);

      expect(result).to.deep.equal([adminId.toString()]);
      expect(findStub.firstCall.args[0]).to.deep.equal({
        orgId,
        role: 'admin',
        isDeleted: { $ne: true },
        // Service accounts are excluded so they cannot be counted as one of
        // an organisation's administrators: were one counted, the last person
        // who can actually sign in could be demoted.
        kind: { $ne: 'service' },
      });
    });

    it('does not include legacy admin-group members', async () => {
      const roleAdmin = new mongoose.Types.ObjectId();
      const groupsFind = sinon.stub(UserGroups, 'find');

      sinon.stub(Users, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().resolves([{ _id: roleAdmin }]),
        }),
      } as any);

      const result = await findOrgAdminUserIds(orgId);

      expect(result).to.deep.equal([roleAdmin.toString()]);
      expect(groupsFind.called).to.equal(false);
    });

    it('skips malformed users and invalid ids', async () => {
      const validId = new mongoose.Types.ObjectId();

      sinon.stub(Users, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().resolves([
            null,
            {},
            { _id: 'not-an-object-id' },
            { _id: validId },
          ]),
        }),
      } as any);

      const result = await findOrgAdminUserIds(orgId);

      expect(result).to.deep.equal([validId.toString()]);
    });
  });

  describe('assertCanDemoteAdmin', () => {
    it('allows demotion when more than one admin exists', async () => {
      const countStub = sinon.stub(Users, 'countDocuments').resolves(2);

      await assertCanDemoteAdmin(orgId);

      expect(countStub.calledOnce).to.equal(true);
    });

    it('rejects when only one admin remains', async () => {
      sinon.stub(Users, 'countDocuments').resolves(1);

      try {
        await assertCanDemoteAdmin(orgId);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(
          'Cannot demote the last admin. Promote another user to admin first.',
        );
      }
    });

    it('passes the session through to count when provided', async () => {
      const session = { id: 'test-session' } as any;
      const tx = { store: 'mongo', session } as any;
      const sessionStub = sinon.stub().callsFake(() => Promise.resolve(2));
      sinon.stub(Users, 'countDocuments').returns({
        session: sessionStub,
      } as any);

      await assertCanDemoteAdmin(orgId, tx);

      expect(sessionStub.calledOnce).to.equal(true);
      expect(sessionStub.firstCall.args[0]).to.equal(session);
    });
  });

  describe('assertCanPromoteAdmin', () => {
    it('allows promotion when current count plus additional stays at 5', async () => {
      const countStub = sinon.stub(Users, 'countDocuments').resolves(4);

      await assertCanPromoteAdmin(orgId);

      expect(countStub.calledOnce).to.equal(true);
    });

    it('rejects when promoting would exceed 5 admins', async () => {
      sinon.stub(Users, 'countDocuments').resolves(5);

      try {
        await assertCanPromoteAdmin(orgId);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(MAX_ORG_ADMINS_MESSAGE);
      }
    });

    it('skips the count when additionalAdmins is 0', async () => {
      const countStub = sinon.stub(Users, 'countDocuments');

      await assertCanPromoteAdmin(orgId, 0);

      expect(countStub.called).to.equal(false);
    });
  });

  describe('saveUserEnsuringOrgRetainsAdmin', () => {
    it('checks then saves when replica set is unavailable and admins remain', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        role: 'member',
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const countStub = sinon.stub(Users, 'countDocuments');
      countStub.onFirstCall().resolves(2); // pre-check
      countStub.onSecondCall().resolves(1); // post-save verify

      await saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, false);

      expect(save.calledOnce).to.equal(true);
      expect(save.firstCall.args[0]).to.equal(undefined);
      expect(countStub.callCount).to.equal(2);
    });

    it('restores admin when non-RS save leaves the org with zero admins', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        role: 'member',
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const countStub = sinon.stub(Users, 'countDocuments');
      countStub.onFirstCall().resolves(2);
      countStub.onSecondCall().resolves(0);
      const updateStub = sinon.stub(Users, 'updateOne').resolves({} as any);

      try {
        await saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, false);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(
          'Cannot demote the last admin. Promote another user to admin first.',
        );
      }

      expect(save.calledOnce).to.equal(true);
      expect(updateStub.calledOnce).to.equal(true);
      expect(updateStub.firstCall.args[1]).to.deep.equal({
        $set: { role: 'admin' },
      });
      expect(updateStub.firstCall.args[0]).to.deep.include({ _id: userId });
    });

    it('non-RS, the lease expired under the check: 503, and the admin is not demoted', async () => {
      leaseHeld = false;
      const save = sinon.stub().resolves();
      sinon.stub(Users, 'findOne').resolves({ _id: userId, orgId, role: 'member', save } as any);
      sinon.stub(Users, 'countDocuments').resolves(2);

      let error: unknown;
      try {
        await saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, false);
      } catch (e) {
        error = e;
      }

      expect(error).to.be.instanceOf(ServiceUnavailableError);
      expect(save.called).to.equal(false);
    });

    it('touches Org then checks then saves inside a transaction when RS is available', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const withTransaction = sinon.stub().callsFake(async (fn: () => Promise<void>) => {
        await fn();
      });
      const endSession = sinon.stub().resolves();
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession,
      } as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(2)),
      } as any);
      const orgUpdate = sinon.stub(Org, 'updateOne').resolves({} as any);

      await saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, true);

      expect(withTransaction.calledOnce).to.equal(true);
      expect(orgUpdate.calledOnce).to.equal(true);
      expect(orgUpdate.firstCall.args[0]).to.deep.include({ _id: orgId });
      expect(orgUpdate.firstCall.args[1]).to.have.nested.property(
        '$set.adminRoleGuardAt',
      );
      expect(save.calledOnce).to.equal(true);
      expect(save.firstCall.args[0]).to.have.property('session');
      expect(endSession.calledOnce).to.equal(true);
    });

    it('does not save when pre-check finds this would demote the last admin', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const withTransaction = sinon.stub().callsFake(async (fn: () => Promise<void>) => {
        await fn();
      });
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(1)),
      } as any);

      try {
        await saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, true);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(
          'Cannot demote the last admin. Promote another user to admin first.',
        );
      }

      expect(save.called).to.equal(false);
    });
  });

  describe('saveUserEnsuringAdminCap', () => {
    it('checks then saves when replica set is unavailable and the cap is not exceeded', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        role: 'admin',
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const countStub = sinon.stub(Users, 'countDocuments');
      countStub.onFirstCall().resolves(4);
      countStub.onSecondCall().resolves(5);

      await saveUserEnsuringAdminCap(orgId, userId, {}, false);

      expect(save.calledOnce).to.equal(true);
      expect(countStub.callCount).to.equal(2);
    });

    it('restores member when non-RS save leaves the org over the cap', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        role: 'admin',
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const countStub = sinon.stub(Users, 'countDocuments');
      countStub.onFirstCall().resolves(4);
      countStub.onSecondCall().resolves(6);
      const updateStub = sinon.stub(Users, 'updateOne').resolves({} as any);

      try {
        await saveUserEnsuringAdminCap(orgId, userId, {}, false);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(MAX_ORG_ADMINS_MESSAGE);
      }

      expect(save.calledOnce).to.equal(true);
      expect(updateStub.calledOnce).to.equal(true);
      expect(updateStub.firstCall.args[1]).to.deep.equal({
        $set: { role: 'member' },
      });
      expect(updateStub.firstCall.args[0]).to.deep.include({ _id: userId });
    });

    // Inside the transaction the count follows the save, so a refusal rolls the save back.
    it('replica set: the count after the save finds 6 admins, so the unit of work throws and the save rolls back', async () => {
      const save = sinon.stub().resolves();
      const user = {
        _id: userId,
        orgId,
        save,
      };
      sinon.stub(Users, 'findOne').resolves(user as any);
      const withTransaction = sinon.stub().callsFake(async (fn: () => Promise<void>) => {
        await fn();
      });
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction,
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(6)),
      } as any);

      try {
        await saveUserEnsuringAdminCap(orgId, userId, {}, true);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(MAX_ORG_ADMINS_MESSAGE);
      }

      expect(save.calledOnce).to.equal(true);
      expect(withTransaction.calledOnce).to.equal(true);
    });

    it('non-RS, the re-count fails after the save: the user is set back to member, then the count error is raised', async () => {
      const save = sinon.stub().resolves();
      sinon.stub(Users, 'findOne').resolves({ _id: userId, orgId, role: 'admin', save } as any);
      const countDown = new Error('count failed');
      const count = sinon.stub(Users, 'countDocuments');
      count.onFirstCall().resolves(4);
      count.onSecondCall().rejects(countDown);
      const updateStub = sinon.stub(Users, 'updateOne').resolves({} as any);

      try {
        await saveUserEnsuringAdminCap(orgId, userId, {}, false);
        expect.fail('expected the count error');
      } catch (error) {
        expect(error).to.equal(countDown);
      }
      expect(save.calledOnce).to.equal(true);
      expect(updateStub.calledOnce).to.equal(true);
      expect(updateStub.firstCall.args[1]).to.deep.equal({ $set: { role: 'member' } });
    });

    it('a user gone before the non-RS save is still re-counted: over the cap it is admin_limit, as before the refactor', async () => {
      sinon.stub(Users, 'findOne').resolves(null);
      const count = sinon.stub(Users, 'countDocuments');
      count.onFirstCall().resolves(4);
      count.onSecondCall().resolves(6);
      const updateStub = sinon.stub(Users, 'updateOne').resolves({} as any);

      try {
        await saveUserEnsuringAdminCap(orgId, userId, {}, false);
        expect.fail('expected BadRequestError');
      } catch (error: any) {
        expect(error.message).to.equal(MAX_ORG_ADMINS_MESSAGE);
      }
      expect(updateStub.calledOnce).to.equal(true);
    });
  });

  // Stubs the repository rather than the models: these pin the order and the
  // unit of work each repository call runs in.
  describe('createUserEnsuringAdminCap', () => {
    const created = { _id: userId, orgId, role: 'admin' };
    const fields = { email: 'new@acme.test', role: 'admin' as const };
    let calls: string[];
    let txs: Record<string, unknown>;
    const stubRepo = (counts: number[], overrides: Record<string, unknown> = {}) => {
      calls = [];
      txs = {};
      let n = 0;
      const repo = {
        countActiveAdmins: sinon.stub().callsFake(async (_o: string, tx?: unknown) => { calls.push('count'); txs.count = tx; return counts[n++]; }),
        lockOrgAdminChanges: sinon.stub().callsFake(async (_o: string, tx: unknown) => { calls.push('lock'); txs.lock = tx; }),
        create: sinon.stub().callsFake(async (_o: string, _f: unknown, tx?: unknown) => { calls.push('create'); txs.create = tx; return created; }),
        deleteById: sinon.stub().callsFake(async () => { calls.push('delete'); }),
        withAdminLease: sinon.stub().callsFake(async (_o: string, fn: (lease: unknown) => Promise<unknown>) => {
          calls.push('lease');
          const lease = { confirm: async () => { calls.push('confirm'); return leaseHeld; } };
          try { return await fn(lease); } finally { calls.push('release'); }
        }),
        ...overrides,
      };
      sinon.stub(userRepo, 'getUserRepository').returns(repo as any);
      return repo;
    };
    // The driver's withTransaction resolves to the callback's result.
    const inSession = () =>
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction: sinon.stub().callsFake((fn: () => Promise<unknown>) => fn()),
        endSession: sinon.stub().resolves(),
      } as any);
    const refusal = async (run: () => Promise<unknown>): Promise<any> => {
      try {
        await run();
      } catch (error) {
        return error;
      }
      return expect.fail('expected a refusal');
    };

    it('non-RS, under the cap: check, create, re-count; nothing undone', async () => {
      const repo = stubRepo([4, 5]);
      expect(await createUserEnsuringAdminCap(orgId, fields, false)).to.equal(created);
      expect(calls).to.deep.equal(['lease', 'count', 'create', 'count', 'release']);
      expect(repo.create.firstCall.args.slice(0, 2)).to.deep.equal([orgId, fields]);
    });

    it('non-RS, already at the cap: refused before anything is created', async () => {
      stubRepo([5]);
      const error = await refusal(() => createUserEnsuringAdminCap(orgId, fields, false));
      expect(error.message).to.equal(MAX_ORG_ADMINS_MESSAGE);
      expect(refusalReason(error)).to.equal('admin_limit');
      expect(calls).to.deep.equal(['lease', 'count', 'release']);
    });

    it('non-RS, over the cap after the write: the new account is hard-deleted, then admin_limit', async () => {
      const repo = stubRepo([4, 6]);
      const error = await refusal(() => createUserEnsuringAdminCap(orgId, fields, false));
      expect(refusalReason(error)).to.equal('admin_limit');
      expect(calls).to.deep.equal(['lease', 'count', 'create', 'count', 'confirm', 'delete', 'release']);
      expect(repo.deleteById.firstCall.args).to.deep.equal([userId]);
    });

    it('non-RS, the undo itself fails: its store error is what the caller gets (same as promotion)', async () => {
      const storeDown = new Error('store down');
      stubRepo([4, 6], { deleteById: sinon.stub().rejects(storeDown) });
      expect(await refusal(() => createUserEnsuringAdminCap(orgId, fields, false))).to.equal(storeDown);
    });

    it('non-RS, the re-count fails after the write: the new account is hard-deleted, then the count error is raised', async () => {
      const countDown = new Error('count failed');
      const repo = stubRepo([], {
        countActiveAdmins: sinon.stub().callsFake(async () => {
          calls.push('count');
          if (calls.filter((c) => c === 'count').length > 1) throw countDown;
          return 4;
        }),
      });
      expect(await refusal(() => createUserEnsuringAdminCap(orgId, fields, false))).to.equal(countDown);
      expect(calls).to.deep.equal(['lease', 'count', 'create', 'count', 'confirm', 'delete', 'release']);
      expect(repo.deleteById.firstCall.args).to.deep.equal([userId]);
    });

    it('non-RS, over the cap but the lease was lost: the account stays (no admin taken back), one WARN with orgId', async () => {
      leaseHeld = false;
      const warn = sinon.spy(Logger.getInstance(), 'warn');
      const repo = stubRepo([4, 6]);
      expect(await createUserEnsuringAdminCap(orgId, fields, false)).to.equal(created);
      expect(calls).to.deep.equal(['lease', 'count', 'create', 'count', 'confirm', 'release']);
      expect(repo.deleteById.called).to.equal(false);
      expect(warn.calledOnce).to.equal(true);
      expect(warn.firstCall.args[1]).to.deep.equal({ orgId });
    });

    it('non-RS, the re-count fails and the lease was lost: the account stays and the create goes on', async () => {
      leaseHeld = false;
      const repo = stubRepo([], {
        countActiveAdmins: sinon.stub().callsFake(async () => {
          calls.push('count');
          if (calls.filter((c) => c === 'count').length > 1) throw new Error('count failed');
          return 4;
        }),
      });
      expect(await createUserEnsuringAdminCap(orgId, fields, false)).to.equal(created);
      expect(calls).to.deep.equal(['lease', 'count', 'create', 'count', 'confirm', 'release']);
      expect(repo.deleteById.called).to.equal(false);
    });

    it('replica set: lock, create, then count, in one unit of work', async () => {
      inSession();
      const repo = stubRepo([5]);
      expect(await createUserEnsuringAdminCap(orgId, fields, true)).to.equal(created);
      expect(calls).to.deep.equal(['lock', 'create', 'count']);
      expect(txs.lock).to.not.equal(undefined);
      expect(txs.count).to.equal(txs.lock);
      expect(txs.create).to.equal(txs.lock);
      expect(repo.deleteById.called).to.equal(false);
    });

    it('replica set, over the cap after the create: admin_limit is thrown inside the unit of work, nothing undone by hand', async () => {
      inSession();
      const repo = stubRepo([6]);
      const error = await refusal(() => createUserEnsuringAdminCap(orgId, fields, true));
      expect(refusalReason(error)).to.equal('admin_limit');
      expect(calls).to.deep.equal(['lock', 'create', 'count']);
      expect(repo.deleteById.called).to.equal(false);
    });
  });
  describe('refusal tags (the audit reason, invisible to the client)', () => {
    const rejection = async (run: () => Promise<unknown>): Promise<unknown> => {
      try {
        await run();
      } catch (error) {
        return error;
      }
      return expect.fail('expected a refusal');
    };
    const inTransaction = (adminCount: number) => {
      sinon.stub(Users, 'findOne').resolves({ _id: userId, orgId, save: sinon.stub().resolves() } as any);
      sinon.stub(mongoose, 'startSession').resolves({
        withTransaction: sinon.stub().callsFake(async (fn: () => Promise<void>) => { await fn(); }),
        endSession: sinon.stub().resolves(),
      } as any);
      sinon.stub(Users, 'countDocuments').returns({
        session: sinon.stub().callsFake(() => Promise.resolve(adminCount)),
      } as any);
      sinon.stub(Org, 'updateOne').resolves({} as any);
    };

    it('last admin, checked before the save: last_admin', async () => {
      sinon.stub(Users, 'countDocuments').resolves(1);
      expect(refusalReason(await rejection(() => assertCanDemoteAdmin(orgId)))).to.equal('last_admin');
    });

    it('last admin, found after a non-transactional save: last_admin', async () => {
      sinon.stub(Users, 'findOne').resolves({ _id: userId, orgId, role: 'member', save: sinon.stub().resolves() } as any);
      const count = sinon.stub(Users, 'countDocuments');
      count.onFirstCall().resolves(2);
      count.onSecondCall().resolves(0);
      sinon.stub(Users, 'updateOne').resolves({} as any);
      expect(refusalReason(await rejection(() => saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, false)))).to.equal('last_admin');
    });

    it('last admin inside a transaction: last_admin survives the unit of work', async () => {
      inTransaction(1);
      expect(refusalReason(await rejection(() => saveUserEnsuringOrgRetainsAdmin(orgId, userId, {}, true)))).to.equal('last_admin');
    });

    it('admin cap, checked before the write: admin_limit', async () => {
      sinon.stub(Users, 'countDocuments').resolves(5);
      expect(refusalReason(await rejection(() => assertCanPromoteAdmin(orgId)))).to.equal('admin_limit');
    });

    it('admin cap, found after a non-transactional save: admin_limit', async () => {
      sinon.stub(Users, 'findOne').resolves({ _id: userId, orgId, role: 'admin', save: sinon.stub().resolves() } as any);
      const count = sinon.stub(Users, 'countDocuments');
      count.onFirstCall().resolves(4);
      count.onSecondCall().resolves(6);
      sinon.stub(Users, 'updateOne').resolves({} as any);
      expect(refusalReason(await rejection(() => saveUserEnsuringAdminCap(orgId, userId, {}, false)))).to.equal('admin_limit');
    });

    it('admin cap inside a transaction: admin_limit survives the unit of work', async () => {
      inTransaction(6);
      expect(refusalReason(await rejection(() => saveUserEnsuringAdminCap(orgId, userId, {}, true)))).to.equal('admin_limit');
    });

    it('the tag is not in the error a client could see', async () => {
      sinon.stub(Users, 'countDocuments').resolves(1);
      const error = (await rejection(() => assertCanDemoteAdmin(orgId))) as Error;
      expect(Object.keys(error)).to.not.include('last_admin');
      expect(JSON.stringify(error)).to.not.include('last_admin');
    });
  });
});
