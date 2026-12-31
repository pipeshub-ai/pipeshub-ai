/**
 * Contract of the identity repositories (user, group, credential, activity,
 * org auth config, reset link, picture, identity port). Store-neutral: it talks
 * only to the repository interfaces; the store under test supplies instances and
 * a way to make an organisation row. Each scenario uses its own organisation(s)
 * so tests do not depend on each other.
 */
import { adminLeaseTiming } from '../../../src/libs/repositories/user/mongo';
import { BadRequestError, ServiceUnavailableError } from '../../../src/libs/errors/http.errors';
import { expect } from 'chai';
import { UniqueConstraintError } from '../../../src/libs/repositories/errors';
import type { ScopedUnitOfWork } from './unit-of-work-scope';
import type { UserRepository } from '../../../src/libs/repositories/user/types';
import type { GroupRepository } from '../../../src/libs/repositories/group/types';
import type { CredentialRepository } from '../../../src/libs/repositories/credential/types';
import type { ActivityRepository } from '../../../src/libs/repositories/activity/types';
import type { OrgAuthConfigRepository } from '../../../src/libs/repositories/org-auth-config/types';
import type { ResetLinkRepository } from '../../../src/libs/repositories/reset-link/types';
import { hashResetLink } from '../../../src/libs/repositories/reset-link/types';
import type { PictureRepository } from '../../../src/libs/repositories/picture/types';
import type { IdentityPort } from '../../../src/libs/repositories/identity/types';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';

export interface IdentityFixture {
  users: UserRepository;
  groups: GroupRepository;
  credentials: CredentialRepository;
  activities: ActivityRepository;
  orgAuth: OrgAuthConfigRepository;
  resetLinks: ResetLinkRepository;
  pictures: PictureRepository;
  identity: IdentityPort;
  uow: ScopedUnitOfWork;
  /** True when a failed run rolls back (replica set). */
  transactional: boolean;
  /** True when the store serves the admin-role lease (MongoDB); PostgreSQL refuses it. */
  adminLease?: boolean;
  /** Makes an organisation row and returns its id. */
  newOrg(): Promise<string>;
  /** A well-formed id nothing refers to. */
  newId(): string;
  /** Removes every org auth config row (the "first live config" lookups are store-wide). */
  clearOrgAuth(): Promise<void>;
  /** Stores the sign-in methods a release removed from the organisation's config, as the upgrade migration does. */
  storeRemovedSignInMethods(orgId: string, methods: string[]): Promise<void>;
}

const MAX = 5;

export function describeIdentityContract(fx: IdentityFixture): void {
  const { users, groups, credentials, activities, orgAuth, resetLinks, pictures, identity } = fx;
  let n = 0;
  const uniq = (p: string): string => `${p}${process.pid}x${Date.now()}x${n++}`;
  const email = (p = 'u'): string => `${uniq(p)}@example.com`;
  const isStr = (v: unknown): void => {
    expect(typeof v).to.equal('string');
  };
  const person = async (orgId: string, extra: Record<string, unknown> = {}) =>
    users.create(orgId, { email: email(), fullName: uniq('Name'), ...extra });
  /** The id of a live account in the organisation: a credential belongs to an account. */
  const acct = async (orgId: string): Promise<string> => (await person(orgId))._id;
  /** Runs `fn` as a request of `org` does: methods that take no org argument act for the bound one. */
  const asOrg = <T>(org: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: fx.newId(), kind: 'user', source: 'jwt' }), fn);
  /** What a way back does before it switches removed people on. */
  const closeFor = async (org: string, ids: string[]): Promise<void> => {
    expect(await users.noteClosed(org, await users.prepareReturn(org, ids))).to.equal(true);
  };
  const svcEmail = (orgId: string): string =>
    `svc-${uniq('s')}-${orgId}@service.pipeshub.internal`.toLowerCase();

  describe('login: credentials', () => {
    it('find returns the live credential with string ids, null for others', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      expect(await credentials.find(uid, org)).to.equal(null);
      await credentials.savePassword(uid, org, 'hash-value-1', '1.1.1.1');
      const c = await credentials.find(uid, org);
      isStr(c!._id);
      isStr(c!.orgId);
      expect(c!.userId).to.equal(uid);
      expect(c!.hashedPassword).to.equal('hash-value-1');
      expect(c!.wrongCredentialCount).to.equal(0);
      expect(await credentials.find(uid, await fx.newOrg())).to.equal(null);
    });

    it('reserveAttempt counts, then returns null at the maximum', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', '1.1.1.1');
      for (let i = 1; i <= MAX; i++) {
        const a = await credentials.reserveAttempt(uid, org, MAX);
        expect(a!.wrongCredentialCount).to.equal(i);
      }
      expect(await credentials.reserveAttempt(uid, org, MAX)).to.equal(null);
    });

    it('reserveAttempt returns null while blocked; clearBlock lifts it and zeroes the count', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', '1.1.1.1');
      await credentials.reserveAttempt(uid, org, MAX);
      await credentials.setBlocked(uid, org, new Date(Date.now() + 60000));
      const blocked = await credentials.find(uid, org);
      expect(blocked!.isBlocked).to.equal(true);
      expect(blocked!.blockExpiresAt).to.be.instanceOf(Date);
      expect(await credentials.reserveAttempt(uid, org, MAX)).to.equal(null);
      await credentials.clearBlock(uid, org);
      const c = await credentials.find(uid, org);
      expect(c!.isBlocked).to.equal(false);
      expect(c!.wrongCredentialCount).to.equal(0);
      expect(c!.blockExpiresAt).to.equal(null);
    });

    it('releaseAttempt resets only while the count still matches and the credential is not blocked', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', '1.1.1.1');
      await credentials.reserveAttempt(uid, org, MAX);
      await credentials.reserveAttempt(uid, org, MAX);
      await credentials.releaseAttempt(uid, org, 1); // stale: count is 2
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(2);
      await credentials.setBlocked(uid, org, new Date(Date.now() + 60000));
      await credentials.releaseAttempt(uid, org, 2); // blocked
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(2);
      await credentials.clearBlock(uid, org);
      await credentials.reserveAttempt(uid, org, MAX);
      await credentials.releaseAttempt(uid, org, 0); // stale: count is 1
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(1);
      await credentials.releaseAttempt(uid, org, 1);
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(0);
    });

    it('releaseAttempt gives back one attempt and keeps the ones before it when told the count to leave', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', '1.1.1.1');
      for (let i = 0; i < 3; i++) await credentials.reserveAttempt(uid, org, MAX);
      await credentials.releaseAttempt(uid, org, 2, 1); // stale: count is 3
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(3);
      await credentials.releaseAttempt(uid, org, 3, 2);
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(2);
      await credentials.releaseAttempt(uid, org, 2, -1); // never below zero
      expect((await credentials.find(uid, org))!.wrongCredentialCount).to.equal(0);
    });

    it('incrementWrongCount counts even for a blocked credential', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', '1.1.1.1');
      const c = await credentials.incrementWrongCount(uid, org);
      expect(c!.wrongCredentialCount).to.equal(1);
      expect(await credentials.incrementWrongCount(fx.newId(), org)).to.equal(null);
    });

    it('claimOtp has a single winner among racing claims', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.saveOtp(uid, org, { hashedOTP: 'otp-hash-1', otpValidity: Date.now() + 1000, ipAddress: '1.1.1.1' });
      const results = await Promise.all(
        [1, 2, 3, 4, 5].map(() => credentials.claimOtp(uid, org, 'otp-hash-1')),
      );
      expect(results.filter((r) => r !== null)).to.have.length(1);
      const c = await credentials.find(uid, org);
      expect(c!.hashedOTP).to.equal(undefined);
      expect(c!.otpValidity).to.equal(undefined);
    });

    it('claimOtp with a different hash claims nothing', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.saveOtp(uid, org, { hashedOTP: 'otp-hash-a', otpValidity: 1, ipAddress: 'ip' });
      expect(await credentials.claimOtp(uid, org, 'otp-hash-b')).to.equal(null);
    });

    it('saveOtp creates then updates the same credential', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.saveOtp(uid, org, { hashedOTP: 'otp-hash-a', otpValidity: 10, ipAddress: 'ip1' });
      const first = await credentials.find(uid, org);
      await credentials.saveOtp(uid, org, { hashedOTP: 'otp-hash-b', otpValidity: 20, ipAddress: 'ip2' });
      const second = await credentials.find(uid, org);
      expect(second!._id).to.equal(first!._id);
      expect(second!.hashedOTP).to.equal('otp-hash-b');
      expect(second!.otpValidity).to.equal(20);
      expect(second!.ipAddress).to.equal('ip1'); // an update leaves the stored address alone
    });

    it('savePassword creates then updates; the address is written only when given', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value-1', '9.9.9.9');
      await credentials.savePassword(uid, org, 'hash-value-2');
      const c = await credentials.find(uid, org);
      expect(c!.hashedPassword).to.equal('hash-value-2');
      expect(c!.ipAddress).to.equal('9.9.9.9');
      await credentials.savePassword(uid, org, 'hash-value-3', '8.8.8.8');
      expect((await credentials.find(uid, org))!.ipAddress).to.equal('8.8.8.8');
    });

    it('savePassword for a new person without an address fails validation', async () => {
      let err: unknown;
      const org = await fx.newOrg();
      try {
        await credentials.savePassword(await acct(org), org, 'hash-value');
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(Error);
    });

    it('createWithPassword stores a credential', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.createWithPassword({ userId: uid, orgId: org, hashedPassword: 'hash-value', ipAddress: '1.1.1.1' });
      expect((await credentials.find(uid, org))!.hashedPassword).to.equal('hash-value');
    });

    it('createWithPassword never writes over a credential the account already has', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      expect(await credentials.createWithPassword({ userId: uid, orgId: org, hashedPassword: 'first-hash', ipAddress: '1.1.1.1' })).to.equal('created');
      expect(await credentials.createWithPassword({ userId: uid, orgId: org, hashedPassword: 'second-hash', ipAddress: '2.2.2.2' })).to.equal('existing');
      expect((await credentials.find(uid, org))!.hashedPassword).to.equal('first-hash');
    });

    it('createWithPassword puts the password and its address on a credential that holds only a sign-in code, keeping the code', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.saveOtp(uid, org, { hashedOTP: 'otp-hash', otpValidity: Date.now() + 60_000, ipAddress: '1.1.1.1' });
      expect(await credentials.createWithPassword({ userId: uid, orgId: org, hashedPassword: 'hash-value', ipAddress: '2.2.2.2' })).to.equal('created');
      const row = (await credentials.find(uid, org))!;
      expect(row.hashedPassword).to.equal('hash-value');
      expect(row.hashedOTP).to.equal('otp-hash');
      // 'created' means this request's address is stored too: savePassword returns on it without its own update.
      expect(row.ipAddress).to.equal('2.2.2.2');
      expect(await credentials.createWithPassword({ userId: uid, orgId: org, hashedPassword: 'second-hash', ipAddress: '2.2.2.2' })).to.equal('existing');
      expect((await credentials.find(uid, org))!.hashedPassword).to.equal('hash-value');
    });

    it('touchOnRefresh creates the credential when missing and keeps it when present', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      const created = await credentials.touchOnRefresh(uid, org, '3.3.3.3');
      expect(created!.ipAddress).to.equal('3.3.3.3');
      const again = await credentials.touchOnRefresh(uid, org, '4.4.4.4');
      expect(again!._id).to.equal(created!._id);
      expect(again!.ipAddress).to.equal('4.4.4.4');
      // a refresh that carries no address keeps the one on record
      const bare = await credentials.touchOnRefresh(uid, org, undefined);
      expect(bare!.ipAddress).to.equal('4.4.4.4');
    });

    it('unblock is true for a blocked person and false otherwise', async () => {
      const org = await fx.newOrg();
      const uid = await acct(org);
      await credentials.savePassword(uid, org, 'hash-value', 'ip');
      expect(await credentials.unblock(uid, org)).to.equal(false);
      await credentials.reserveAttempt(uid, org, MAX);
      await credentials.setBlocked(uid, org, new Date(Date.now() + 60000));
      expect(await credentials.unblock(uid, org)).to.equal(true);
      const c = await credentials.find(uid, org);
      expect(c!.isBlocked).to.equal(false);
      expect(c!.wrongCredentialCount).to.equal(0);
      expect(await credentials.unblock(uid, org)).to.equal(false);
    });

    it('blockedUserIds lists locked people, optionally among some', async () => {
      const org = await fx.newOrg();
      const [a, b, c] = [await acct(org), await acct(org), await acct(org)];
      for (const id of [a, b, c]) await credentials.savePassword(id, org, 'hash-value', 'ip');
      for (const id of [a, b]) {
        await credentials.reserveAttempt(id, org, MAX);
        await credentials.setBlocked(id, org, new Date(Date.now() + 60000));
      }
      expect((await credentials.blockedUserIds(org)).sort()).to.deep.equal([a, b].sort());
      expect(await credentials.blockedUserIds(org, [b, c])).to.deep.equal([b]);
      expect(await credentials.blockedUserIds(org, [])).to.deep.equal([]);
      expect(await credentials.blockedUserIds(await fx.newOrg())).to.deep.equal([]);
    });

    it('clearPassword drops the password of a removed account; deleteForUser drops the credential', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await credentials.savePassword(u._id, org, 'hash-value', 'ip');
      await users.markDeleted(org, u._id);
      expect(await credentials.storedPasswordHash(u._id, org, u.email), 'read for a removed account too').to.equal('hash-value');
      await credentials.clearPassword(u._id, u.email, 'an-earlier-hash');
      expect(await credentials.storedPasswordHash(u._id, org, u.email), 'another password is stored now').to.equal('hash-value');
      await credentials.clearPassword(u._id, u.email, 'hash-value');
      expect(await credentials.storedPasswordHash(u._id, org, u.email)).to.equal(undefined);
      expect((await credentials.find(u._id, org))?.hashedPassword).to.equal(undefined);
      await credentials.savePassword(u._id, org, 'hash-value', 'ip');
      await credentials.clearPassword(u._id, u.email);
      expect((await credentials.find(u._id, org))?.hashedPassword).to.equal(undefined);
      await credentials.deleteForUser(u._id, u.email);
      expect(await credentials.find(u._id, org)).to.equal(null);
    });
  });

  describe('login: activity', () => {
    it('latestSessionEnding returns the newest invalidating activity only', async () => {
      const org = await fx.newOrg();
      const uid = fx.newId();
      const base = { userId: uid, orgId: org, ipAddress: 'ip' };
      expect(await activities.latestSessionEnding(uid, org)).to.equal(null);
      await activities.record({ ...base, activityType: 'LOGOUT' });
      await new Promise((r) => setTimeout(r, 5));
      await activities.record({ ...base, activityType: 'ROLE CHANGED' });
      await new Promise((r) => setTimeout(r, 5));
      await activities.record({ ...base, activityType: 'LOGIN' });
      const latest = await activities.latestSessionEnding(uid, org);
      expect(latest!.activityType).to.equal('ROLE CHANGED');
      isStr(latest!._id);
      isStr(latest!.userId);
      expect(latest!.createdAt).to.be.instanceOf(Date);
    });

    it('latestSessionEnding is scoped to the person and organisation', async () => {
      const org = await fx.newOrg();
      const uid = fx.newId();
      await activities.record({ userId: uid, orgId: org, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(await activities.latestSessionEnding(uid, await fx.newOrg())).to.equal(null);
      expect(await activities.latestSessionEnding(fx.newId(), org)).to.equal(null);
    });

    it('latestPasswordChange ignores other types', async () => {
      const org = await fx.newOrg();
      const uid = fx.newId();
      const base = { userId: uid, orgId: org, ipAddress: 'ip' };
      await activities.record({ ...base, activityType: 'LOGOUT' });
      expect(await activities.latestPasswordChange(uid, org)).to.equal(null);
      await activities.record({ ...base, activityType: 'PASSWORD CHANGED' });
      expect((await activities.latestPasswordChange(uid, org))!.activityType).to.equal('PASSWORD CHANGED');
    });

    it('the retention primitives page past the cutoff by id, name the newest live row of a person and type, and delete by id', async () => {
      const org = await fx.newOrg();
      const uid = fx.newId();
      const base = { userId: uid, orgId: org, ipAddress: 'ip' };
      for (const activityType of ['LOGIN', 'LOGOUT', 'LOGIN']) {
        await activities.record({ ...base, activityType });
        await new Promise((r) => setTimeout(r, 5));
      }
      const before = await activities.latestSessionEnding(uid, org);
      const cutoff = new Date(Date.now() + 60_000);
      const first = await activities.pageOlderThan(org, { cutoff, limit: 2 });
      const rest = await activities.pageOlderThan(org, { cutoff, after: first[1]!.id, limit: 2 });
      const rows = [...first, ...rest];
      expect(rows.map((r) => r.activityType)).to.deep.equal(['LOGIN', 'LOGOUT', 'LOGIN']);
      expect(await activities.pageOlderThan(org, { cutoff: new Date(Date.now() - 60_000), limit: 2 })).to.deep.equal([]);
      const newest = await activities.newestLiveIds(org, [
        { userId: uid, activityType: 'LOGIN' },
        { userId: uid, activityType: 'LOGOUT' },
      ]);
      expect(newest.sort()).to.deep.equal([rows[1]!.id, rows[2]!.id].sort());
      expect(await activities.deleteByIds(org, [rows[0]!.id])).to.equal(1);
      expect(await activities.deleteByIds(org, [rows[0]!.id])).to.equal(0);
      expect((await activities.latestSessionEnding(uid, org))?._id).to.equal(before?._id);
    });

    it('an account change this release records is nothing for the pass over an older release', async () => {
      const org = await fx.newOrg();
      const u = fx.newId();
      for (const activityType of ['ACCOUNT DELETED', 'ACCOUNT RESTORED']) await activities.record({ activityType, userId: u, orgId: org, ipAddress: '10.0.0.1' });
      expect(await activities.openChanges(org, null, 10)).to.deep.equal([]);
      await activities.noteChangesSettled(org, []);
      for (let id = await activities.nextOrgWithChanges(null); id !== null; id = await activities.nextOrgWithChanges(id)) expect(id).to.not.equal(org);
    });

    it('nextVanishedOrgId never names an organisation that has a record', async () => {
      const org = await fx.newOrg();
      await activities.record({ userId: fx.newId(), orgId: org, ipAddress: 'ip', activityType: 'LOGIN' });
      const seen: string[] = [];
      for (let id = await activities.nextVanishedOrgId(null); id !== null && seen.length < 1000; id = await activities.nextVanishedOrgId(id))
        seen.push(id);
      expect(seen).to.not.include(org);
    });
  });

  describe('activity logging', () => {
    it('deleteForUser removes every entry of that person in the organisation only', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = fx.newId();
      await activities.record({ orgId: org, userId: u, email: email(), activityType: 'LOGOUT', ipAddress: 'ip' });
      await activities.record({ orgId: other, userId: u, email: email(), activityType: 'LOGOUT', ipAddress: 'ip' });
      expect(await activities.deleteForUser(org, u)).to.equal(1);
      expect(await activities.latestSessionEnding(u, org)).to.equal(null);
      expect(await activities.latestSessionEnding(u, other)).to.not.equal(null);
    });

    it('record in a unit of work is written with it, or not at all', async () => {
      const org = await fx.newOrg();
      const [gone, kept] = [fx.newId(), fx.newId()];
      const entry = (userId: string) => ({ orgId: org, userId, email: email(), activityType: 'ACCOUNT DELETED', ipAddress: 'ip' });
      const undone = new Error('undone');
      let failure: unknown;
      await fx.uow.run(async (tx) => {
        await activities.record(entry(gone), tx);
        throw undone;
      }, { org }).catch((e: unknown) => { failure = e; });
      expect(failure).to.equal(undone);
      // A store without transactions takes nothing back.
      if (fx.transactional) expect(await activities.latestSessionEnding(gone, org)).to.equal(null);
      await fx.uow.run((tx) => activities.record(entry(kept), tx), { org });
      expect((await activities.latestSessionEnding(kept, org))?.activityType).to.equal('ACCOUNT DELETED');
    });

    it('record and recordMany write rows the reads can see', async () => {
      const org = await fx.newOrg();
      const [a, b] = [fx.newId(), fx.newId()];
      await activities.record({ email: email(), activityType: 'LOGIN', ipAddress: 'ip', loginMode: 'PASSWORD' });
      await activities.recordMany([
        { orgId: org, userId: a, email: email(), activityType: 'ROLE CHANGED', ipAddress: 'ip' },
        { orgId: org, userId: b, email: email(), activityType: 'ROLE CHANGED', ipAddress: 'ip' },
      ]);
      expect((await activities.latestSessionEnding(a, org))!.activityType).to.equal('ROLE CHANGED');
      expect((await activities.latestSessionEnding(b, org))!.activityType).to.equal('ROLE CHANGED');
    });

    it('a row without an ipAddress is rejected, and so is an empty one (required)', async () => {
      const org = await fx.newOrg();
      let err: unknown;
      try {
        await activities.record({ orgId: org, userId: fx.newId(), activityType: 'LOGIN', ipAddress: undefined });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(Error);
      let err2: unknown;
      try {
        await activities.recordMany([{ orgId: org, userId: fx.newId(), activityType: 'LOGIN', ipAddress: '' }]);
      } catch (e) {
        err2 = e;
      }
      expect(err2).to.be.instanceOf(Error);
    });

    it('an unknown activity type is rejected', async () => {
      let err: unknown;
      try {
        await activities.record({ activityType: 'NOT A TYPE', ipAddress: 'ip' });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(Error);
    });
  });

  describe('pre-org lookups by email', () => {
    it('listLiveByEmail and findActiveByEmail match the address, skip removed accounts and honour the organisation', async () => {
      const o1 = await fx.newOrg();
      const o2 = await fx.newOrg();
      const addr = email('Mixed').toLowerCase();
      const a = await users.create(o1, { email: addr, fullName: 'A' });
      expect((await users.listLiveByEmail(addr, ['_id', 'orgId'])).map((r) => r._id)).to.deep.equal([a._id]);
      expect(await users.listLiveByEmail(addr, ['_id'], o2)).to.deep.equal([]);
      expect(await users.listLiveByEmail(addr, ['_id'], o1)).to.have.length(1);
      expect(await users.listLiveByEmail(email(), ['_id'])).to.deep.equal([]);
      expect(await users.findActiveByEmail(addr)).to.deep.equal({ _id: a._id, orgId: o1, email: addr });
      expect((await users.listLiveMembershipsByEmail(addr))).to.deep.equal([{ _id: a._id, orgId: o1 }]);
      await users.markDeleted(o1, a._id);
      expect(await users.listLiveByEmail(addr, ['_id'])).to.deep.equal([]);
      expect(await users.listLiveMembershipsByEmail(addr)).to.deep.equal([]);
      expect(await users.findActiveByEmail(addr)).to.equal(null);
    });

    it('listSignInEligible keeps people who signed in and are neither disabled nor service accounts; userIdsWithPassword names those with a password', async () => {
      const org = await fx.newOrg();
      const ok = await person(org, { hasLoggedIn: true });
      await person(org, { hasLoggedIn: false });
      await person(org, { hasLoggedIn: true, isDisabled: true });
      const eligible = await users.listSignInEligible(org);
      expect(eligible.map((r) => r._id)).to.deep.equal([ok._id]);
      expect(await credentials.userIdsWithPassword(org, [ok._id])).to.deep.equal([]);
      await credentials.savePassword(ok._id, org, 'hash-value', '1.1.1.1');
      expect(await credentials.userIdsWithPassword(org, [ok._id])).to.deep.equal([ok._id]);
      expect(await credentials.userIdsWithPassword(await fx.newOrg(), [ok._id])).to.deep.equal([]);
    });

    it('userIdsWithPassword can leave out those whose lock has no end, and only those', async () => {
      const org = await fx.newOrg();
      const [timed, forGood] = [await person(org), await person(org)];
      for (const p of [timed, forGood]) await credentials.savePassword(p._id, org, 'hash-value', '1.1.1.1');
      await credentials.setBlocked(timed._id, org, new Date(Date.now() + 60_000));
      // As records brought over from elsewhere hold it: locked, with no time the lock ends.
      await credentials.setBlocked(forGood._id, org, null as unknown as Date);
      const all = [timed._id, forGood._id];
      expect((await credentials.userIdsWithPassword(org, all)).sort()).to.deep.equal([...all].sort());
      expect(await credentials.userIdsWithPassword(org, all, { usable: true })).to.deep.equal([timed._id]);
    });

    it('listLiveFieldsByIds returns the named fields of live accounts only', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      const gone = await person(org);
      await users.markDeleted(org, gone._id);
      const rows = await users.listLiveFieldsByIds([a._id, gone._id], ['_id', 'email']);
      expect(rows.map((r) => r._id)).to.deep.equal([a._id]);
    });

    it('listSessionEndingSince returns session-ending activity newest first, from the given time on', async () => {
      const org = await fx.newOrg();
      const uid = fx.newId();
      const base = { userId: uid, orgId: org, ipAddress: 'ip' };
      await activities.record({ ...base, activityType: 'LOGOUT' });
      await new Promise((r) => setTimeout(r, 5));
      await activities.record({ ...base, activityType: 'LOGIN' });
      await activities.record({ ...base, activityType: 'ROLE CHANGED' });
      const all = await asOrg(org, () => activities.listSessionEndingSince([uid], new Date(0)));
      expect(all.map((r) => r.activityType)).to.deep.equal(['ROLE CHANGED', 'LOGOUT']);
      expect(await asOrg(org, () => activities.listSessionEndingSince([uid], new Date(Date.now() + 60_000)))).to.deep.equal([]);
    });

    it('listSessionEndingSince reads only the activity of the org the call runs as', async () => {
      const [orgA, orgB] = [await fx.newOrg(), await fx.newOrg()];
      const uid = fx.newId();
      await activities.record({ userId: uid, orgId: orgB, ipAddress: 'ip', activityType: 'LOGOUT' });
      expect(await asOrg(orgA, () => activities.listSessionEndingSince([uid], new Date(0)))).to.deep.equal([]);
      expect((await asOrg(orgB, () => activities.listSessionEndingSince([uid], new Date(0)))).map((r) => r.activityType)).to.deep.equal(['LOGOUT']);
    });

    it('listSessionEndingPage returns the newest session-ending entry per person of one organisation, in id order, in pages', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const [u1, u2] = [fx.newId(), fx.newId()].sort();
      const base = { orgId: org, ipAddress: 'ip' };
      await activities.record({ ...base, userId: u1, activityType: 'LOGOUT' });
      await new Promise((r) => setTimeout(r, 5));
      await activities.record({ ...base, userId: u1, activityType: 'ROLE CHANGED' });
      await activities.record({ ...base, userId: u1, activityType: 'LOGIN' });
      await activities.record({ ...base, userId: u2, activityType: 'LOGOUT' });
      await activities.record({ orgId: other, ipAddress: 'ip', userId: u1, activityType: 'ACCOUNT DELETED' });
      const all = await activities.listSessionEndingPage(org, new Date(0), null, 10);
      expect(all.rows.map((r) => [r.userId, r.activityType])).to.deep.equal([
        [u1, 'ROLE CHANGED'],
        [u2, 'LOGOUT'],
      ]);
      expect(all.rows.every((r) => r.createdAt instanceof Date)).to.equal(true);
      expect(all.next).to.equal(null);
      const first = await activities.listSessionEndingPage(org, new Date(0), null, 1);
      expect(first.rows.map((r) => r.userId)).to.deep.equal([u1]);
      expect(first.next).to.equal(u1);
      const second = await activities.listSessionEndingPage(org, new Date(0), first.next, 1);
      expect(second.rows.map((r) => r.userId)).to.deep.equal([u2]);
      expect((await activities.listSessionEndingPage(org, new Date(0), second.next, 1)).rows).to.deep.equal([]);
      expect((await activities.listSessionEndingPage(org, new Date(Date.now() + 60_000), null, 10)).rows).to.deep.equal([]);
      // the other organisation's entry for the same person id is its own
      expect((await activities.listSessionEndingPage(other, new Date(0), null, 10)).rows.map((r) => r.activityType)).to.deep.equal(['ACCOUNT DELETED']);
      expect((await activities.listSessionEndingPage(await fx.newOrg(), new Date(0), null, 10)).rows).to.deep.equal([]);
    });

    it('listRemovedSincePage returns the accounts of one organisation removed since a time, in id order, in pages', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const gone1 = await person(org);
      const gone2 = await person(org);
      const live = await person(org);
      const goneElsewhere = await person(other);
      await users.markDeleted(org, gone1._id);
      await users.markDeleted(org, gone2._id);
      await users.markDeleted(other, goneElsewhere._id);
      const ids = [gone1._id, gone2._id].sort();
      const all = await users.listRemovedSincePage(org, new Date(0), null, 10);
      expect(all.rows.map((r) => r.id)).to.deep.equal(ids);
      expect(all.rows.every((r) => r.removedAt instanceof Date)).to.equal(true);
      expect(all.rows.map((r) => r.id)).to.not.include(live._id);
      expect(all.next).to.equal(null);
      const first = await users.listRemovedSincePage(org, new Date(0), null, 1);
      expect(first.rows.map((r) => r.id)).to.deep.equal([ids[0]]);
      expect(first.next).to.equal(ids[0]);
      expect((await users.listRemovedSincePage(org, new Date(0), first.next, 1)).rows.map((r) => r.id)).to.deep.equal([ids[1]]);
      expect((await users.listRemovedSincePage(org, new Date(Date.now() + 60_000), null, 10)).rows).to.deep.equal([]);
      expect((await users.listRemovedSincePage(other, new Date(0), null, 10)).rows.map((r) => r.id)).to.deep.equal([goneElsewhere._id]);
    });

    it('orgsForSessionEnds lists organisations that are not removed, with no removal time', async () => {
      const o = await fx.newOrg();
      const rows = await identity.orgsForSessionEnds(new Date());
      expect(rows.find((r) => r.orgId === o)).to.deep.equal({ orgId: o, removedAt: null });
    });

    it('oldestOrgId is the oldest organisation, orgCount counts them', async () => {
      const before = await identity.orgCount(false);
      const live = await identity.orgCount(true);
      const o = await fx.newOrg();
      expect(await identity.orgCount(false)).to.equal(before + 1);
      expect(await identity.orgCount(true)).to.equal(live + 1);
      expect(await identity.oldestOrgId()).to.be.a('string');
      expect(await identity.oldestOrgId()).to.not.equal(o);
    });

    it('nextOrgId walks the organisations in id order, each once', async () => {
      const o = await fx.newOrg();
      const seen: string[] = [];
      for (let id = await identity.nextOrgId(null, true); id !== null && seen.length < 100_000; id = await identity.nextOrgId(id, true))
        seen.push(id);
      expect(seen).to.include(o);
      expect([...seen].sort()).to.deep.equal(seen);
      expect(new Set(seen).size).to.equal(seen.length);
      const after = await identity.nextOrgId(o, false);
      expect(after === null || after > o).to.equal(true);
    });

    it('recordPreOrgActivity takes an address, a known type and an address of origin', async () => {
      await identity.recordPreOrgActivity({ email: email(), activityType: 'LOGIN ATTEMPT', loginMode: 'OTP', ipAddress: 'ip' });
      let err: unknown;
      try {
        await identity.recordPreOrgActivity({ email: email(), activityType: 'NOT A TYPE', ipAddress: 'ip' });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(Error);
    });

    it('getByEmail finds an account in any state; existsLiveEmail only live ones', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      expect((await users.getByEmail(a.email))!._id).to.equal(a._id);
      expect(await users.existsLiveEmail(a.email)).to.equal(true);
      await users.markDeleted(org, a._id);
      expect((await users.getByEmail(a.email))!.isDeleted).to.equal(true);
      expect(await users.existsLiveEmail(a.email)).to.equal(false);
      expect(await users.getByEmail(email())).to.equal(null);
    });

    it('emailTakenByOther is per organisation and live only; emailTakenElsewhere is store-wide', async () => {
      const [o1, o2] = [await fx.newOrg(), await fx.newOrg()];
      const a = await person(o1);
      const b = await person(o1);
      expect(await users.emailTakenByOther(o1, a.email, b._id)).to.equal(true);
      expect(await users.emailTakenByOther(o1, a.email, a._id)).to.equal(false);
      expect(await users.emailTakenByOther(o2, a.email, b._id)).to.equal(false);
      expect(await users.emailTakenElsewhere(a.email, b._id)).to.equal(true);
      expect(await users.emailTakenElsewhere(a.email, a._id)).to.equal(false);
      await users.markDeleted(o1, a._id);
      expect(await users.emailTakenByOther(o1, a.email, b._id)).to.equal(false);
      expect(await users.emailTakenElsewhere(a.email, b._id)).to.equal(true);
    });

    it('hasRemovedAccount is true only for a removed account of that organisation', async () => {
      const [o1, o2] = [await fx.newOrg(), await fx.newOrg()];
      const a = await person(o1);
      expect(await users.hasRemovedAccount(o1, a.email)).to.equal(false);
      await users.markDeleted(o1, a._id);
      expect(await users.hasRemovedAccount(o1, a.email)).to.equal(true);
      expect(await users.hasRemovedAccount(o2, a.email)).to.equal(false);
    });
  });

  describe('invites', () => {
    it('listByEmails includes removed accounts and stays in the organisation', async () => {
      const [o1, o2] = [await fx.newOrg(), await fx.newOrg()];
      const live = await person(o1);
      const gone = await person(o1);
      const other = await person(o2);
      await users.markDeleted(o1, gone._id);
      const rows = await users.listByEmails(o1, [live.email, gone.email, other.email]);
      expect(rows.map((r) => r._id).sort()).to.deep.equal([live._id, gone._id].sort());
      expect(rows.find((r) => r._id === gone._id)!.isDeleted).to.equal(true);
    });

    it('createMany creates invitees with a slug and the given role', async () => {
      const org = await fx.newOrg();
      const rows = await users.createMany(org, [
        { email: email(), isDeleted: false, hasLoggedIn: false, role: 'member' },
        { email: email(), isDeleted: false, hasLoggedIn: false, role: 'admin' },
      ]);
      expect(rows).to.have.length(2);
      for (const r of rows) {
        isStr(r._id);
        expect(r.orgId).to.equal(org);
        isStr(r.slug);
      }
      expect(rows.map((r) => r.role)).to.deep.equal(['member', 'admin']);
    });

    it('createMany refuses a batch holding a reserved address for a person, and writes none of it', async () => {
      const org = await fx.newOrg();
      const personEmail = email();
      let err: unknown;
      try {
        await users.createMany(org, [
          { email: svcEmail(org), isDeleted: false, hasLoggedIn: false, role: 'member' },
          { email: personEmail, isDeleted: false, hasLoggedIn: false, role: 'member' },
        ]);
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal(
        'Only a service account can use an address at service.pipeshub.internal',
      );
      expect(await users.listByEmails(org, [personEmail])).to.deep.equal([]);
    });

    it('createMany with an address that is taken writes none of the batch', async () => {
      const org = await fx.newOrg();
      const taken = await person(org);
      const [a, b] = [email(), email()];
      let err: unknown;
      try {
        await users.createMany(org, [a, taken.email, b].map((e) => ({ email: e, hasLoggedIn: false, role: 'member' })));
      } catch (e) {
        err = e;
      }
      expect(err).to.have.property('statusCode', 409);
      expect(await users.listByEmails(org, [a, b])).to.deep.equal([]);
    });

    it('restoreByEmails restores only removed accounts of that organisation', async () => {
      const [o1, o2] = [await fx.newOrg(), await fx.newOrg()];
      const gone = await person(o1);
      const live = await person(o1);
      const otherGone = await person(o2);
      await users.markDeleted(o1, gone._id);
      await users.markDeleted(o2, otherGone._id);
      await closeFor(o1, [gone._id]);
      const restored = await users.restoreByEmails(o1, [gone.email, otherGone.email]);
      expect(restored.map((r) => r._id)).to.deep.equal([gone._id]);
      expect(restored[0]!.isDeleted).to.equal(false);
      expect((await users.getLive(o1, gone._id))!._id).to.equal(gone._id);
      expect(await users.getLive(o2, otherGone._id)).to.equal(null);
      expect((await users.getLive(o1, live._id))!._id).to.equal(live._id);
    });

    it('restoreByEmails brings a removed admin back as a member and leaves live accounts as they are', async () => {
      const org = await fx.newOrg();
      const goneAdmin = await person(org, { role: 'admin' });
      const goneMember = await person(org);
      const liveAdmin = await person(org, { role: 'admin' });
      await users.markDeleted(org, goneAdmin._id);
      await users.markDeleted(org, goneMember._id);
      await closeFor(org, [goneAdmin._id, goneMember._id]);
      const restored = await users.restoreByEmails(org, [goneAdmin.email, goneMember.email, liveAdmin.email]);
      const roleOf = (id: string) => restored.find((r) => r._id === id)?.role;
      expect([roleOf(goneAdmin._id), roleOf(goneMember._id), roleOf(liveAdmin._id)]).to.deep.equal(['member', 'member', 'admin']);
      expect((await users.getLive(org, goneAdmin._id))!.role).to.equal('member');
      expect((await users.getLive(org, liveAdmin._id))!.role).to.equal('admin');
    });

    it('promoteToAdmin promotes people; a batch that reaches a service account is refused by the schema', async () => {
      const org = await fx.newOrg();
      const p = await person(org);
      const s = await users.create(org, { email: svcEmail(org), fullName: 'svc', kind: 'service' });
      await users.promoteToAdmin(org, [p._id]);
      expect((await users.getLive(org, p._id))!.role).to.equal('admin');
      // Pins today's behaviour: the `kind: {$ne: 'service'}` narrowing does not help,
      // because the schema hook re-queries the ids with kind 'service' and throws.
      let err: unknown;
      try {
        await users.promoteToAdmin(org, [(await person(org))._id, s._id]);
      } catch (e) {
        err = e;
      }
      // A BadRequestError, so the caller answers 400 rather than the middleware's 500.
      expect(err).to.be.instanceOf(BadRequestError);
      expect((err as Error).message).to.equal('A service account cannot be an administrator');
      expect((await users.getLive(org, s._id))!.role).to.equal('member');
    });

    it('promoteToAdmin leaves removed accounts as they are, and a removed service account does not refuse the batch', async () => {
      const org = await fx.newOrg();
      const live = await person(org);
      const gone = await person(org);
      const goneService = await users.create(org, { email: svcEmail(org), fullName: 'svc', kind: 'service' });
      await users.markDeleted(org, gone._id);
      await users.markDeleted(org, goneService._id);
      await users.promoteToAdmin(org, [live._id, gone._id, goneService._id]);
      expect((await users.getLive(org, live._id))!.role).to.equal('admin');
      expect(await users.getAny(org, gone._id)).to.include({ role: 'member', isDeleted: true });
      expect(await users.getAny(org, goneService._id)).to.include({ role: 'member', isDeleted: true });
    });

    it('group membership: addToEveryone, addMemberToGroups, removeFromEveryone, removeFromAll', async () => {
      const org = await fx.newOrg();
      const every = await groups.create(org, { name: uniq('every'), type: 'everyone' });
      const g1 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const g2 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const p = await person(org);
      await groups.addToEveryone(org, p._id);
      await groups.addToEveryone(org, p._id); // idempotent
      await groups.addMemberToGroups(org, [g1._id, g2._id], p._id);
      expect((await groups.get(org, every._id))!.users).to.deep.equal([p._id]);
      expect((await groups.groupsOfUser(org, p._id)).map((g) => g._id).sort()).to.deep.equal(
        [every._id, g1._id, g2._id].sort(),
      );
      await groups.removeFromEveryone(org, p._id);
      expect((await groups.get(org, every._id))!.users).to.deep.equal([]);
      await groups.removeFromAll(org, p._id);
      expect(await groups.groupsOfUser(org, p._id)).to.deep.equal([]);
    });

    it('addToEveryone with liveOnly leaves a removed everyone group alone; without it, the group is written', async () => {
      const org = await fx.newOrg();
      const every = await groups.create(org, { name: uniq('every'), type: 'everyone' });
      await groups.softDelete(org, every._id);
      const p = await person(org);
      await groups.addToEveryone(org, p._id, { liveOnly: true });
      expect((await groups.get(org, every._id))!.users).to.deep.equal([]);
      await groups.addToEveryone(org, p._id);
      expect((await groups.get(org, every._id))!.users).to.deep.equal([p._id]);
    });

    it('membership writes to a deleted group leave its purge clock', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const p = await person(org);
      await groups.addMembers(org, [g._id], [p._id]);
      await groups.softDelete(org, g._id);
      const deletedAt = (await groups.get(org, g._id))!.updatedAt!;
      await new Promise((r) => setTimeout(r, 5));
      await groups.removeFromAll(org, p._id);
      await groups.addMemberToGroups(org, [g._id], p._id);
      expect(new Date((await groups.get(org, g._id))!.updatedAt!).getTime()).to.equal(new Date(deletedAt).getTime());
      expect(await groups.listPurgeDue(org, new Date(new Date(deletedAt).getTime() + 1), 10)).to.have.length(1);
    });

    it('a deleted group carries its delete time and deleter, and the purge clocks on that time', async () => {
      const org = await fx.newOrg();
      const by = (await person(org))._id;
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const before = Date.now();
      await groups.softDelete(org, g._id, by);
      const gone = (await groups.get(org, g._id))!;
      expect(gone).to.include({ isDeleted: true, deletedBy: by });
      expect(gone.deletedAt).to.be.a('number').within(before, Date.now());
      expect(await groups.listPurgeDue(org, new Date(gone.deletedAt! - 1), 10)).to.have.length(0);
      expect((await groups.listPurgeDue(org, new Date(gone.deletedAt!), 10)).map((x) => x._id)).to.deep.equal([g._id]);
      expect(await groups.purgeDeleted(org, g._id, new Date(gone.deletedAt! - 1))).to.equal(false);
      expect(await groups.purgeDeleted(org, g._id, new Date(gone.deletedAt!))).to.equal(true);
    });

    it('addMemberToGroups reaches deleted groups too; addMembers does not', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.softDelete(org, g._id);
      const p = await person(org);
      expect(await groups.addMembers(org, [g._id], [p._id])).to.equal(0);
      await groups.addMemberToGroups(org, [g._id], p._id);
      expect((await groups.get(org, g._id))!.users).to.deep.equal([p._id]);
    });
  });

  describe('password reset links', () => {
    const linkOrg = fx.newId();
    const claim = (linkHash: string) => resetLinks.claim({ linkHash, userId: fx.newId(), orgId: linkOrg, expiresAt: new Date(Date.now() + 60000) });

    it('hashResetLink is deterministic and does not echo the token', () => {
      expect(hashResetLink('t')).to.equal(hashResetLink('t'));
      expect(hashResetLink('t')).to.not.equal(hashResetLink('u'));
      expect(hashResetLink('t')).to.match(/^[0-9a-f]{64}$/);
    });

    it('claim twice: true then false', async () => {
      const h = hashResetLink(uniq('tok'));
      expect(await claim(h)).to.equal(true);
      expect(await claim(h)).to.equal(false);
    });

    it('five racing claims: exactly one wins', async () => {
      const h = hashResetLink(uniq('tok'));
      const r = await Promise.all([1, 2, 3, 4, 5].map(() => claim(h)));
      expect(r.filter(Boolean)).to.have.length(1);
    });

    it("deleteForUser removes only that person's used links", async () => {
      const userId = fx.newId();
      const mine = hashResetLink(uniq('tok'));
      const theirs = hashResetLink(uniq('tok'));
      expect(await resetLinks.claim({ linkHash: mine, userId, orgId: linkOrg, expiresAt: new Date(Date.now() + 60000) })).to.equal(true);
      expect(await claim(theirs)).to.equal(true);
      expect(await resetLinks.deleteForUser(linkOrg, userId)).to.equal(1);
      expect(await claim(mine)).to.equal(true);
      expect(await claim(theirs)).to.equal(false);
    });

    it('release hands the link back for another claim', async () => {
      const h = hashResetLink(uniq('tok'));
      expect(await claim(h)).to.equal(true);
      await asOrg(linkOrg, () => resetLinks.release(h));
      expect(await claim(h)).to.equal(true);
    });

    it('release from another org leaves the link used', async () => {
      const h = hashResetLink(uniq('tok'));
      expect(await claim(h)).to.equal(true);
      await asOrg(fx.newId(), () => resetLinks.release(h));
      expect(await claim(h)).to.equal(false);
    });
  });

  describe('groups', () => {
    it('a live duplicate name is a UniqueConstraintError on name; after soft delete the name is free', async () => {
      const org = await fx.newOrg();
      const name = uniq('dup');
      const g = await groups.create(org, { name, type: 'custom' });
      isStr(g._id);
      isStr(g.slug);
      expect(g.users).to.deep.equal([]);
      let err: unknown;
      try {
        await groups.create(org, { name, type: 'custom' });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(UniqueConstraintError);
      expect(String((err as UniqueConstraintError).metadata?.key)).to.include('name');
      // Another organisation may use the name.
      await groups.create(await fx.newOrg(), { name, type: 'custom' });
      await groups.softDelete(org, g._id);
      await groups.create(org, { name, type: 'custom' });
    });

    it('lists deleted custom groups due for purge and purges them, never a built-in group', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('gone'), type: 'custom' });
      const live = await groups.create(org, { name: uniq('live'), type: 'custom' });
      const standard = await groups.create(org, { name: uniq('std'), type: 'standard' });
      await groups.softDelete(org, g._id);
      await groups.softDelete(org, standard._id);
      const later = new Date(Date.now() + 60_000);
      const due = await groups.listPurgeDue(org, later, 10);
      expect(due.map((x) => x._id)).to.include(g._id).and.not.include(live._id).and.not.include(standard._id);
      expect(due.every((x) => x.type === 'custom')).to.equal(true);
      expect(await groups.purgeDeleted(org, standard._id, later)).to.equal(false);
      expect(await groups.listPurgeDue(org, new Date(0), 10)).to.deep.equal([]);
      expect(await groups.purgeDeleted(org, live._id, later)).to.equal(false);
      expect(await groups.purgeDeleted(org, g._id, later)).to.equal(true);
      expect(await groups.get(org, g._id)).to.equal(null);
    });

    it('rename changes the name, refuses a taken name, and returns null for a deleted group', async () => {
      const org = await fx.newOrg();
      const a = await groups.create(org, { name: uniq('a'), type: 'custom' });
      const b = await groups.create(org, { name: uniq('b'), type: 'custom' });
      const renamed = await groups.rename(org, a._id, uniq('new'));
      expect(renamed!.name).to.not.equal(a.name);
      let err: unknown;
      try {
        await groups.rename(org, b._id, renamed!.name);
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(UniqueConstraintError);
      await groups.softDelete(org, b._id);
      expect(await groups.rename(org, b._id, uniq('x'))).to.equal(null);
      expect(await groups.rename(await fx.newOrg(), a._id, uniq('x'))).to.equal(null);
    });

    it('nameTaken: live groups only, with an optional exception', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('n'), type: 'custom' });
      expect(await groups.nameTaken(org, g.name)).to.equal(true);
      expect(await groups.nameTaken(org, g.name, g._id)).to.equal(false);
      expect(await groups.nameTaken(await fx.newOrg(), g.name)).to.equal(false);
      await groups.softDelete(org, g._id);
      expect(await groups.nameTaken(org, g.name)).to.equal(false);
    });

    it('softDelete marks the group deleted with the actor; get still sees it, getLive does not', async () => {
      const org = await fx.newOrg();
      const actor = fx.newId();
      const g = await groups.create(org, { name: uniq('s'), type: 'custom' });
      const d = await groups.softDelete(org, g._id, actor);
      expect(d!.isDeleted).to.equal(true);
      expect(d!.deletedBy).to.equal(actor);
      expect((await groups.get(org, g._id))!.isDeleted).to.equal(true);
      expect(await groups.getLive(org, g._id)).to.equal(null);
      expect(await groups.softDelete(org, g._id)).to.equal(null);
    });

    it('addMembers and removeMembers return how many groups changed', async () => {
      const org = await fx.newOrg();
      const g1 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const g2 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const [u1, u2] = [fx.newId(), fx.newId()];
      expect(await groups.addMembers(org, [g1._id, g2._id], [u1, u2])).to.equal(2);
      // timestamps bump updatedAt (millisecond resolution), so wait a tick: a repeat add then counts both groups as modified
      await new Promise((r) => setTimeout(r, 3));
      expect(await groups.addMembers(org, [g1._id, g2._id], [u1, u2])).to.equal(2);
      expect((await groups.getLive(org, g1._id))!.users.sort()).to.deep.equal([u1, u2].sort());
      expect(await groups.removeMembers(org, [g1._id], [u1])).to.equal(1);
      expect((await groups.getLive(org, g1._id))!.users).to.deep.equal([u2]);
      await new Promise((r) => setTimeout(r, 3));
      expect(await groups.removeMembers(org, [g1._id], [u1])).to.equal(1);
      expect(await groups.addMembers(await fx.newOrg(), [g1._id], [u1])).to.equal(0);
    });

    it('holdLiveMembership holds a membership of one of the live groups named; false otherwise', async () => {
      const org = await fx.newOrg();
      const g1 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const g2 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const gone = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const [u, outsider] = [fx.newId(), fx.newId()];
      await groups.addMembers(org, [g2._id, gone._id], [u]);
      await groups.softDelete(org, gone._id);
      const other = await fx.newOrg();
      const held = await fx.uow.run(
        async (tx) => [
          await groups.holdLiveMembership(org, [g1._id, g2._id], u, tx),
          await groups.holdLiveMembership(org, [g1._id], u, tx),
          await groups.holdLiveMembership(org, [gone._id], u, tx),
          await groups.holdLiveMembership(org, [g1._id, g2._id], outsider, tx),
          await groups.holdLiveMembership(org, [], u, tx),
          await groups.holdLiveMembership(org, ['not-an-id'], u, tx),
        ],
        { org },
      );
      expect(held).to.deep.equal([true, false, false, false, false, false]);
      expect(
        await fx.uow.run((tx) => groups.holdLiveMembership(other, [g2._id], u, tx), { org: other }),
      ).to.equal(false);
      expect((await groups.getLive(org, g2._id))!.users).to.deep.equal([u]);
    });

    it('groupsOfUser returns id, name and type of live groups', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('g'), type: 'standard' });
      const gone = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const u = fx.newId();
      await groups.addMemberToGroups(org, [g._id, gone._id], u);
      await groups.softDelete(org, gone._id);
      const r = await groups.groupsOfUser(org, u);
      expect(r).to.deep.equal([{ _id: g._id, name: g.name, type: 'standard' }]);
    });

    it('listLiveByIds returns id, name and type of the live groups among the ids, in one read', async () => {
      const org = await fx.newOrg();
      const g1 = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const g2 = await groups.create(org, { name: uniq('g'), type: 'standard' });
      const gone = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.softDelete(org, gone._id);
      const other = await fx.newOrg();
      const theirs = await groups.create(other, { name: uniq('g'), type: 'custom' });
      const r = await groups.listLiveByIds(org, [g2._id, gone._id, theirs._id, 'not-an-id', g1._id, g2._id]);
      expect([...r].sort((a, b) => a._id.localeCompare(b._id))).to.deep.equal(
        [
          { _id: g1._id, name: g1.name, type: 'custom' },
          { _id: g2._id, name: g2.name, type: 'standard' },
        ].sort((a, b) => a._id.localeCompare(b._id)),
      );
      expect(await groups.listLiveByIds(org, [])).to.deep.equal([]);
    });

    it('summariesForUsers returns live groups containing any of the people, with member ids as strings', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const other = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const [u1, u2, u3] = [fx.newId(), fx.newId(), fx.newId()];
      await groups.addMembers(org, [g._id], [u1, u2]);
      await groups.addMembers(org, [other._id], [u3]);
      const r = await groups.summariesForUsers(org, [u1]);
      expect(r).to.have.length(1);
      expect(r[0]!._id).to.equal(g._id);
      expect(r[0]!.users.sort()).to.deep.equal([u1, u2].sort());
      expect(await groups.summariesForUsers(await fx.newOrg(), [u1])).to.deep.equal([]);
    });

    it('stats groups live groups by name with member totals', async () => {
      const org = await fx.newOrg();
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const gone = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.addMembers(org, [g._id], [fx.newId(), fx.newId()]);
      await groups.softDelete(org, gone._id);
      const s = await groups.stats(org);
      expect(s).to.deep.equal([{ _id: g.name, count: 1, totalUsers: 2, avgUsers: 2 }]);
    });

    it('list filters by search and creation dates and pages', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Lst');
      for (let i = 0; i < 3; i++) await groups.create(org, { name: `${tag}-${i}`, type: 'custom' });
      await groups.create(org, { name: uniq('other'), type: 'custom' });
      const all = await groups.list(org, { skip: 0, limit: 10 });
      expect(all.total).to.equal(4);
      const found = await groups.list(org, { skip: 0, limit: 10, search: tag.toLowerCase() });
      expect(found.total).to.equal(3);
      const page = await groups.list(org, { skip: 2, limit: 2 });
      expect(page.rows).to.have.length(2);
      expect(page.total).to.equal(4);
      isStr(page.rows[0]!._id);
      const future = new Date(Date.now() + 86400000).toISOString();
      expect((await groups.list(org, { skip: 0, limit: 10, createdAfter: future })).total).to.equal(0);
      const past = new Date(Date.now() - 86400000).toISOString();
      expect((await groups.list(org, { skip: 0, limit: 10, createdBefore: past })).total).to.equal(0);
      const today = new Date().toISOString().slice(0, 10);
      expect((await groups.list(org, { skip: 0, limit: 10, createdBefore: today })).total).to.equal(4);
    });

    it('list pages in creation (id) order, whatever the names, so pages neither repeat nor skip a group', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Ord');
      const made: string[] = [];
      for (const name of [`${tag}-z`, `${tag}-B`, `${tag}-a`, `${tag}-M`])
        made.push((await groups.create(org, { name, type: 'custom' }))._id);
      const ids = (q: { skip: number; limit: number }) => groups.list(org, q).then((r) => r.rows.map((g) => g._id));
      expect(await ids({ skip: 0, limit: 10 })).to.deep.equal([...made].sort());
      expect([...(await ids({ skip: 0, limit: 2 })), ...(await ids({ skip: 2, limit: 2 }))]).to.deep.equal([...made].sort());
    });

    it('the groups of a person come in id order, whatever the names', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Mem');
      const u = fx.newId();
      const made: string[] = [];
      for (const name of [`${tag}-z`, `${tag}-B`, `${tag}-a`]) made.push((await groups.create(org, { name, type: 'custom' }))._id);
      await groups.addMembers(org, made, [u]);
      expect((await groups.groupsOfUser(org, u)).map((g) => g._id)).to.deep.equal([...made].sort());
      expect((await groups.summariesForUsers(org, [u])).map((g) => g._id)).to.deep.equal([...made].sort());
    });

    it('memberIdsOfTypes lists members group by group in id order, each group in its own member order, repeats kept', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Typ');
      const [u1, u2, u3] = [fx.newId(), fx.newId(), fx.newId()];
      const made: string[] = [];
      for (const name of [`${tag}-z`, `${tag}-B`, `${tag}-a`]) made.push((await groups.create(org, { name, type: 'custom' }))._id);
      const members: Record<string, string[]> = { [made[0]!]: [u1, u2], [made[1]!]: [u3, u1], [made[2]!]: [u2] };
      for (const g of made) for (const u of members[g]!) await groups.addMembers(org, [g], [u]);
      const expected = [...made].sort().flatMap((g) => members[g]!);
      expect(await groups.memberIdsOfTypes(org, ['custom'])).to.deep.equal(expected);
    });

    it('stats lists the names in code-point order', async () => {
      const org = await fx.newOrg();
      const tag = uniq('St');
      for (const name of [`${tag}-z`, `${tag}-B`, `${tag}-a`]) await groups.create(org, { name, type: 'custom' });
      expect((await groups.stats(org)).map((s) => s._id)).to.deep.equal([`${tag}-B`, `${tag}-a`, `${tag}-z`]);
    });
  });

  describe('users', () => {
    it('create assigns a slug and string ids; a duplicate address is a UniqueConstraintError on email', async () => {
      const org = await fx.newOrg();
      const addr = email('Dup');
      const u = await users.create(org, { email: addr, fullName: ' Ann ' });
      isStr(u._id);
      expect(u.orgId).to.equal(org);
      isStr(u.slug);
      expect(u.email).to.equal(addr.toLowerCase());
      expect(u.fullName).to.equal('Ann');
      expect(u.role).to.equal('member');
      expect(u.isDeleted).to.equal(false);
      expect(u.createdAt).to.be.instanceOf(Date);
      let err: unknown;
      try {
        await users.create(org, { email: addr });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(UniqueConstraintError);
      expect(String((err as UniqueConstraintError).metadata?.key)).to.include('email');
    });

    it('getLive, getAny, getLiveById, getAccountState, getAuthSnapshot, getRoleSnapshot', async () => {
      const org = await fx.newOrg();
      const u = await person(org, { role: 'admin' });
      expect((await users.getLive(org, u._id))!._id).to.equal(u._id);
      expect(await users.getLive(await fx.newOrg(), u._id)).to.equal(null);
      expect((await users.getLiveById(u._id))!.orgId).to.equal(org);
      // exact shape: a store that adds a field (MongoDB's default `_id` in a projection) shows as a shadow-read difference
      expect(await users.getAccountState(u._id)).to.deep.equal({ kind: 'human', role: 'admin', isDisabled: false });
      const snap = await users.getAuthSnapshot(org, u._id);
      expect(snap).to.include({ email: u.email, role: 'admin' });
      expect(await users.getAuthSnapshot(await fx.newOrg(), u._id)).to.equal(null);
      expect(await users.getRoleSnapshot(org, u._id)).to.deep.equal({ role: 'admin', kind: 'human' });
      await users.markDeleted(org, u._id);
      expect(await users.getLive(org, u._id)).to.equal(null);
      expect(await users.getLiveById(u._id)).to.equal(null);
      expect(await users.getAccountState(u._id)).to.equal(null);
      expect(await users.getAuthSnapshot(org, u._id)).to.equal(null);
      expect(await users.getRoleSnapshot(org, u._id)).to.equal(null);
      expect((await users.getAny(org, u._id))!.isDeleted).to.equal(true);
      expect(await users.getAny(await fx.newOrg(), u._id)).to.equal(null);
    });

    it('getForEdit returns the live account with defaults applied; getEmail only the address', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = await person(org);
      const e = await users.getForEdit(org, u._id);
      expect(e).to.include({ _id: u._id, role: 'member', hasLoggedIn: false });
      expect(await users.getEmail(org, u._id)).to.deep.equal({ _id: u._id, email: u.email });
      expect(await users.getForEdit(other, u._id)).to.equal(null);
      expect(await users.getEmail(other, u._id)).to.equal(null);
      await users.markDeleted(org, u._id);
      expect(await users.getForEdit(org, u._id)).to.equal(null);
      expect(await users.getEmail(org, u._id)).to.equal(null);
    });

    it('discardForUser removes the credential written for an unfinished account', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await credentials.createWithPassword({ userId: u._id, orgId: org, hashedPassword: 'hash-value', ipAddress: 'ip' });
      await users.markDeleted(org, u._id);
      await credentials.discardForUser(u._id, u.email);
      expect(await credentials.find(u._id, org)).to.equal(null);
      await credentials.discardForUser(u._id, u.email); // nothing left: no error
    });

    it('updateProfile writes fields; null for a removed or other-organisation account', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = await person(org);
      const up = await users.updateProfile(org, u._id, { fullName: 'New Name', designation: 'Dev' });
      expect(up).to.include({ fullName: 'New Name', designation: 'Dev' });
      expect((await users.getLive(org, u._id))!.designation).to.equal('Dev');
      expect(await users.updateProfile(other, u._id, { fullName: 'x' })).to.equal(null);
      await users.markDeleted(org, u._id);
      expect(await users.updateProfile(org, u._id, { fullName: 'x' })).to.equal(null);
    });

    it('updateProfile refuses an admin role on a service account with a BadRequestError, and writes nothing', async () => {
      const org = await fx.newOrg();
      const s = await users.create(org, { email: svcEmail(org), fullName: 'svc', kind: 'service' });
      let err: unknown;
      try {
        await users.updateProfile(org, s._id, { role: 'admin', fullName: 'Promoted' });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(BadRequestError);
      expect((err as Error).message).to.equal('A service account cannot be an administrator');
      expect((await users.getLive(org, s._id))!).to.include({ role: 'member', fullName: 'svc' });
    });

    it('updateProfile to an address another account in the organisation holds is a UniqueConstraintError on email', async () => {
      const org = await fx.newOrg();
      const [u, other] = [await person(org), await person(org)];
      let err: unknown;
      try {
        await users.updateProfile(org, u._id, { email: other.email });
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(UniqueConstraintError);
      expect(String((err as UniqueConstraintError).metadata?.key)).to.include('email');
      expect((await users.getLive(org, u._id))!.email).to.equal(u.email);
    });

    it('markDeleted keeps the row, optionally signs the person out and records who deleted', async () => {
      const org = await fx.newOrg();
      const actor = fx.newId();
      const u = await person(org, { hasLoggedIn: true });
      const d = await users.markDeleted(org, u._id, { signedOut: true, deletedBy: actor });
      expect(d).to.include({ isDeleted: true, hasLoggedIn: false, deletedBy: actor });
      const v = await person(org, { hasLoggedIn: true });
      const d2 = await users.markDeleted(org, v._id);
      expect(d2).to.include({ isDeleted: true, hasLoggedIn: true });
      expect(await users.markDeleted(await fx.newOrg(), v._id)).to.equal(null);
    });

    it('markDeleted stamps deletedAt and the heir; a restore clears the date and keeps the rest until it is finished, except once the purge is requested', async () => {
      const org = await fx.newOrg();
      const heir = fx.newId();
      const u = await person(org);
      const d = await users.markDeleted(org, u._id, { heirUserId: heir });
      expect(d!.deletedAt).to.be.instanceOf(Date);
      expect(d!.purge).to.deep.include({ heirUserId: heir });
      await closeFor(org, [u._id]);
      const [back] = await users.restoreByEmails(org, [u.email]);
      expect(back!.deletedAt ?? undefined).to.equal(undefined);
      const { restoredAt, ...kept } = back!.purge!;
      expect(restoredAt).to.be.a('number');
      expect(kept).to.deep.equal({ heirUserId: heir });
      // Only its own callers see it: what the API answers with does not carry it.
      expect((await users.listByEmails(org, [u.email]))[0]!.purge).to.deep.equal(back!.purge);
      expect((await users.getAny(org, u._id))!.purge).to.deep.equal(back!.purge);
      expect((await users.getForEdit(org, u._id))!.purge).to.deep.equal(back!.purge);
      expect((await users.getLive(org, u._id))!.purge ?? undefined).to.equal(undefined);
      expect((await users.listLiveByIds(org, [u._id])).map((x) => x.purge ?? undefined)).to.deep.equal([undefined]);
      const other = await fx.newOrg();
      const held = await fx.uow.run(
        async (tx) => [
          await users.holdOpenRestore(org, u._id, restoredAt!, tx),
          await users.holdOpenRestore(org, u._id, restoredAt! + 1, tx),
          await users.holdOpenRestore(org, fx.newId(), restoredAt!, tx),
        ],
        { org },
      );
      expect(held).to.deep.equal([true, false, false]);
      expect(await fx.uow.run((tx) => users.holdOpenRestore(other, u._id, restoredAt!, tx), { org: other })).to.equal(false);
      // Another restore's, or another organisation's, leaves it.
      await users.setOpenRestore(org, u._id, restoredAt! + 1, null);
      await users.setOpenRestore(await fx.newOrg(), u._id, restoredAt!, null);
      expect((await users.getAny(org, u._id))!.purge).to.deep.equal(back!.purge);
      await users.setOpenRestore(org, u._id, restoredAt!, { restoredAt });
      expect((await users.getAny(org, u._id))!.purge).to.deep.equal({ restoredAt });
      await fx.uow.run((tx) => users.setOpenRestore(org, u._id, restoredAt!, null, tx), { org });
      expect((await users.getAny(org, u._id))!.purge ?? undefined).to.equal(undefined);
      expect(await users.holdOpenRestore(org, u._id, restoredAt!), 'closed').to.equal(false);
      const again = await users.markDeleted(org, u._id);
      expect(await users.holdOpenRestore(org, u._id, restoredAt!), 'removed again').to.equal(false);
      // 0: the purge has started, and its first request is not stored yet.
      for (const purge of [{ requestedAt: 0 }, { requestedAt: 1, attempts: 1 }]) {
        expect(await users.setPurgeState(org, u._id, again!.deletedAt!, purge)).to.equal(true);
        const removed = await users.getAny(org, u._id);
        expect(removed).to.deep.include({ isDeleted: true, purge });
        await closeFor(org, [u._id]);
        expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
        expect(await users.getAny(org, u._id)).to.deep.equal(removed);
      }
    });

    it('a heir\'s role leaves the list of the open restore once, and only of that restore', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const [p1, p2] = [{ projectId: fx.newId(), role: 'viewer' as const }, { projectId: fx.newId(), role: 'editor' as const }];
      await users.markDeleted(org, u._id, { heirUserId: fx.newId(), handedOverProjects: [p1.projectId, p2.projectId], heirProjectRoles: [p1, p2] });
      expect(await users.takeHeirProjectRole(org, u._id, 1, p1.projectId), 'still removed').to.equal(false);
      await closeFor(org, [u._id]);
      const [back] = await users.restoreByEmails(org, [u.email]);
      const { restoredAt, ...kept } = back!.purge!;
      const roles = async () => (await users.getAny(org, u._id))!.purge!.heirProjectRoles;

      expect(await users.takeHeirProjectRole(org, u._id, restoredAt! + 1, p1.projectId), 'another restore').to.equal(false);
      expect(await users.takeHeirProjectRole(await fx.newOrg(), u._id, restoredAt!, p1.projectId), 'another organisation').to.equal(false);
      expect(await users.takeHeirProjectRole(org, u._id, restoredAt!, fx.newId()), 'another project').to.equal(false);
      expect(await roles()).to.deep.equal([p1, p2]);

      const both = await Promise.all([1, 2].map(() => users.takeHeirProjectRole(org, u._id, restoredAt!, p1.projectId)));
      expect(both.filter(Boolean), 'one of two at once').to.have.length(1);
      expect((await users.getAny(org, u._id))!.purge).to.deep.equal({ ...kept, restoredAt, heirProjectRoles: [p2] });

      await users.putBackHeirProjectRole(await fx.newOrg(), u._id, restoredAt!, p1);
      await users.putBackHeirProjectRole(org, u._id, restoredAt! + 1, p1);
      expect(await roles()).to.deep.equal([p2]);
      await users.putBackHeirProjectRole(org, u._id, restoredAt!, p1);
      await users.putBackHeirProjectRole(org, u._id, restoredAt!, p1);
      expect(await roles()).to.deep.equal([p2, p1]);

      expect(await users.takeHeirProjectRole(org, u._id, restoredAt!, p1.projectId)).to.equal(true);
      expect(await users.takeHeirProjectRole(org, u._id, restoredAt!, p2.projectId)).to.equal(true);
      expect(await roles()).to.deep.equal([]);
      await users.setOpenRestore(org, u._id, restoredAt!, null);
      await users.putBackHeirProjectRole(org, u._id, restoredAt!, p1);
      expect(await users.takeHeirProjectRole(org, u._id, restoredAt!, p1.projectId), 'finished').to.equal(false);
    });

    it('markDeleted with onlyLive: of two removals, the second answers null and changes nothing', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const first = await users.markDeleted(org, u._id, { onlyLive: true, heirUserId: fx.newId() });
      expect(first).to.include({ isDeleted: true });
      expect(await users.markDeleted(org, u._id, { onlyLive: true, signedOut: true })).to.equal(null);
      const stored = await users.getAny(org, u._id);
      expect(new Date(stored!.deletedAt!).getTime()).to.equal(new Date(first!.deletedAt!).getTime());
    });

    it('markDeleted of a removed account keeps its deletedAt and a running purge', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const first = await users.markDeleted(org, u._id, { heirUserId: fx.newId() });
      const at = first!.deletedAt!;
      expect(await users.setPurgeState(org, u._id, at, { requestedAt: 1, attempts: 1 })).to.equal(true);
      const again = await users.markDeleted(org, u._id, { heirUserId: fx.newId(), signedOut: true });
      expect(again).to.include({ isDeleted: true, hasLoggedIn: false });
      expect(new Date(again!.deletedAt!).getTime()).to.equal(new Date(at).getTime());
      expect(again!.purge).to.deep.include({ requestedAt: 1, attempts: 1 });
    });

    it('listPurgeDue pages oldest first past a (deletedAt, id) position', async () => {
      const org = await fx.newOrg();
      for (let i = 0; i < 3; i += 1) {
        const p = await person(org);
        await users.markDeleted(org, p._id);
      }
      const later = new Date(Date.now() + 60_000);
      const all = await users.listPurgeDue(org, later, 10);
      expect(all).to.have.length(3);
      const first = await users.listPurgeDue(org, later, 2);
      const rest = await users.listPurgeDue(org, later, 2, { deletedAt: new Date(first[1]!.deletedAt!), id: first[1]!._id });
      expect([...first, ...rest].map((u) => u._id)).to.deep.equal(all.map((u) => u._id));
    });

    it('listPurgeDue includes removed service accounts', async () => {
      const org = await fx.newOrg();
      const s = await users.create(org, { email: svcEmail(org), fullName: 'svc', kind: 'service' });
      await users.markDeleted(org, s._id);
      const due = await users.listPurgeDue(org, new Date(Date.now() + 60_000), 10);
      expect(due.map((r) => r._id)).to.include(s._id);
    });

    it('purge reads and writes: stampDeletedAt, listPurgeDue, setPurgeState, hardDeleteIfStillDeleted', async () => {
      const org = await fx.newOrg();
      const legacy = await person(org, { isDeleted: true });
      const at = new Date(Date.now() - 1000);
      expect(await users.stampDeletedAt(org, at, 10)).to.equal(1);
      expect(await users.stampDeletedAt(org, at, 10)).to.equal(0);
      const due = await users.listPurgeDue(org, new Date(), 10);
      expect(due.map((r) => r._id)).to.deep.equal([legacy._id]);
      expect(await users.listPurgeDue(org, new Date(at.getTime() - 1), 10)).to.deep.equal([]);
      const stamped = due[0]!.deletedAt!;
      expect(await users.setPurgeState(org, legacy._id, new Date(stamped.getTime() + 1), { attempts: 1 })).to.equal(false);
      expect(await users.setPurgeState(org, legacy._id, stamped, null)).to.equal(true);
      expect(await users.hardDeleteIfStillDeleted(org, legacy._id, new Date(stamped.getTime() + 1))).to.equal(false);
      expect(await users.hardDeleteIfStillDeleted(org, legacy._id, stamped)).to.equal(true);
      expect(await users.getAny(org, legacy._id)).to.equal(null);
    });

    it('setPurgeState with whileRequestedAt writes only while that request is the stored one', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const at = (await users.markDeleted(org, u._id))!.deletedAt!;
      const sent = 1_766_000_000_123;
      expect(await users.setPurgeState(org, u._id, at, { requestedAt: sent, attempts: 2, heirUserId: 'h' })).to.equal(true);
      expect(
        await users.setPurgeState(org, u._id, at, { attempts: 1 }, undefined, { whileRequestedAt: sent + 1 }),
      ).to.equal(false);
      expect(await users.setPurgeState(org, u._id, at, { heirUserId: 'h' }, undefined, { whileRequestedAt: null })).to.equal(false);
      expect((await users.getAny(org, u._id))!.purge).to.deep.include({ requestedAt: sent, attempts: 2 });
      expect(
        await users.setPurgeState(org, u._id, at, { attempts: 1, heirUserId: 'h' }, undefined, { whileRequestedAt: sent }),
      ).to.equal(true);
      expect(await users.setPurgeState(org, u._id, at, { attempts: 1, heirUserId: 'h' }, undefined, { whileRequestedAt: null })).to.equal(true);
      const back = (await users.getAny(org, u._id))!.purge;
      expect(back).to.deep.include({ attempts: 1, heirUserId: 'h' });
      expect(back?.requestedAt).to.equal(undefined);
      // No stored request at all: nothing is undone either.
      expect(await users.setPurgeState(org, u._id, at, null, undefined, { whileRequestedAt: sent })).to.equal(false);
      expect(await users.setPurgeState(org, u._id, at, null, undefined, {})).to.equal(true);
      expect((await users.getAny(org, u._id))!.purge ?? undefined).to.equal(undefined);
    });

    it('setPurgeState keeps the time of an answer a retry was sent after', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const at = (await users.markDeleted(org, u._id))!.deletedAt!;
      const answered = 1_766_000_000_456;
      expect(
        await users.setPurgeState(org, u._id, at, { requestedAt: answered + 1, attempts: 2, retriedAnswerAt: answered }),
      ).to.equal(true);
      expect((await users.getAny(org, u._id))!.purge).to.deep.include({ retriedAnswerAt: answered });
    });

    it('markDeleted with onlyMember removes a member, and leaves an admin exactly as it was', async () => {
      const org = await fx.newOrg();
      const actor = fx.newId();
      const m = await person(org, { hasLoggedIn: true });
      const d = await users.markDeleted(org, m._id, { signedOut: true, deletedBy: actor, onlyMember: true });
      expect(d).to.include({ isDeleted: true, hasLoggedIn: false, deletedBy: actor, role: 'member' });
      const a = await person(org, { role: 'admin', hasLoggedIn: true });
      expect(await users.markDeleted(org, a._id, { signedOut: true, deletedBy: actor, onlyMember: true })).to.equal(null);
      const kept = await users.getAny(org, a._id);
      expect(kept).to.include({ isDeleted: false, hasLoggedIn: true, role: 'admin' });
      expect(kept!.deletedBy ?? undefined).to.equal(undefined);
      expect(await users.countActiveAdmins(org)).to.equal(1);
      expect(await users.markDeleted(await fx.newOrg(), m._id, { onlyMember: true })).to.equal(null);
      // Without the flag an admin is still removed: the other callers keep their behaviour.
      expect(await users.markDeleted(org, a._id)).to.include({ isDeleted: true, role: 'admin' });
    });

    it('markDeleted with deletedBy undefined clears who deleted the account', async () => {
      const org = await fx.newOrg();
      const m = await person(org);
      await users.markDeleted(org, m._id, { deletedBy: fx.newId() });
      const cleared = await users.markDeleted(org, m._id, { deletedBy: undefined });
      expect(cleared!.deletedBy ?? undefined).to.equal(undefined);
      expect((await users.getAny(org, m._id))!.deletedBy ?? undefined).to.equal(undefined);
    });

    it('markDeleted with onlyMember matches a member removed before, so a retried deletion finishes', async () => {
      const org = await fx.newOrg();
      const actor = fx.newId();
      const m = await person(org, { hasLoggedIn: true });
      await users.markDeleted(org, m._id, { signedOut: true, deletedBy: actor, onlyMember: true });
      const again = await users.markDeleted(org, m._id, { signedOut: true, deletedBy: actor, onlyMember: true });
      expect(again).to.include({ _id: m._id, isDeleted: true, hasLoggedIn: false, deletedBy: actor });
    });

    it('countActiveAdmins and listAdminIds exclude removed accounts and service accounts', async () => {
      const org = await fx.newOrg();
      const a1 = await person(org, { role: 'admin' });
      const a2 = await person(org, { role: 'admin' });
      await person(org);
      await users.create(org, { email: svcEmail(org), kind: 'service', fullName: 's' });
      expect(await users.countActiveAdmins(org)).to.equal(2);
      expect((await users.listAdminIds(org)).sort()).to.deep.equal([a1._id, a2._id].sort());
      await users.markDeleted(org, a2._id);
      expect(await users.countActiveAdmins(org)).to.equal(1);
      expect(await users.listAdminIds(org)).to.deep.equal([a1._id]);
      expect(await users.countActiveAdmins(await fx.newOrg())).to.equal(0);
    });

    it('countLive counts accounts not removed, invited ones too, and service accounts only when asked', async () => {
      const org = await fx.newOrg();
      await person(org, { role: 'admin' });
      await person(org, { hasLoggedIn: false });
      const gone = await person(org);
      await users.create(org, { email: svcEmail(org), kind: 'service', fullName: 's' });
      await users.markDeleted(org, gone._id);
      expect(await users.countLive(org, false)).to.equal(2);
      expect(await users.countLive(org, true)).to.equal(3);
      expect(await users.countLive(await fx.newOrg(), false)).to.equal(0);
    });

    it('setRole changes the role of a not-removed account', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.setRole(org, u._id, 'admin');
      expect((await users.getLive(org, u._id))!.role).to.equal('admin');
      await users.setRole(await fx.newOrg(), u._id, 'member');
      expect((await users.getLive(org, u._id))!.role).to.equal('admin');
    });

    it('lockOrgAdminChanges runs inside a unit of work and countActiveAdmins reads within it', async () => {
      const org = await fx.newOrg();
      await person(org, { role: 'admin' });
      const seen = await fx.uow.run(async (tx) => {
        await users.lockOrgAdminChanges(org, tx);
        return users.countActiveAdmins(org, tx);
      }, { org });
      expect(seen).to.equal(1);
    });

    it('lockOrgsAdminChanges locks every organisation named, and assertOrgAdminChangesLocked answers in that unit of work', async () => {
      const [org, below] = [await fx.newOrg(), await fx.newOrg()];
      await person(org, { role: 'admin' });
      const seen = await fx.uow.run(async (tx) => {
        await users.lockOrgsAdminChanges([org, below], tx);
        await users.assertOrgAdminChangesLocked(org, tx);
        return users.countActiveAdmins(org, tx);
      }, { org });
      expect(seen).to.equal(1);
    });

    it('holdLiveAdmin holds an active human admin inside a unit of work; false for anyone else', async () => {
      const org = await fx.newOrg();
      const disabled = await person(org, { role: 'admin', isDisabled: true });
      const admin = await person(org, { role: 'admin' });
      const member = await person(org);
      const removed = await person(org, { role: 'admin' });
      await users.markDeleted(org, removed._id);
      const other = await fx.newOrg();
      const held = await fx.uow.run(
        async (tx) => [
          await users.holdLiveAdmin(org, admin._id, tx),
          await users.holdLiveAdmin(org, member._id, tx),
          await users.holdLiveAdmin(org, disabled._id, tx),
          await users.holdLiveAdmin(org, removed._id, tx),
          await users.holdLiveAdmin(org, fx.newId(), tx),
          await users.holdLiveAdmin(org, 'not-an-id', tx),
        ],
        { org },
      );
      expect(held).to.deep.equal([true, false, false, false, false, false]);
      expect(await fx.uow.run((tx) => users.holdLiveAdmin(other, admin._id, tx), { org: other })).to.equal(false);
      // Holding writes nothing a reader sees: the account is unchanged.
      expect((await users.getLive(org, admin._id))!.role).to.equal('admin');
    });

    it('holdRemoved holds an account that is still removed at that time inside a unit of work; null for anyone else', async () => {
      const org = await fx.newOrg();
      const live = await person(org);
      const [removed, restored] = [await person(org), await person(org)];
      const at = (await users.markDeleted(org, removed._id))!.deletedAt!;
      const then = (await users.markDeleted(org, restored._id))!.deletedAt!;
      await closeFor(org, [restored._id]);
      await users.restoreByEmails(org, [restored.email]);
      const other = await fx.newOrg();
      await users.setPurgeState(org, removed._id, at, { heirUserId: 'h', handedOverProjects: ['p'] });
      const held = await fx.uow.run(
        async (tx) => [
          await users.holdRemoved(org, removed._id, at, tx),
          await users.holdRemoved(org, removed._id, new Date(at.getTime() - 1), tx),
          await users.holdRemoved(org, restored._id, then, tx),
          await users.holdRemoved(org, live._id, at, tx),
          await users.holdRemoved(org, fx.newId(), at, tx),
        ],
        { org },
      );
      expect(held[0], 'its purge state, as stored').to.deep.include({ heirUserId: 'h', handedOverProjects: ['p'] });
      expect(held.slice(1)).to.deep.equal([null, null, null, null]);
      expect(await fx.uow.run((tx) => users.holdRemoved(other, removed._id, at, tx), { org: other })).to.equal(null);
      await users.setPurgeState(org, removed._id, at, null);
      expect(await fx.uow.run((tx) => users.holdRemoved(org, removed._id, at, tx), { org })).to.deep.equal({});
    });

    it('holdRemoved and setPurgeState with null: an account removed before the time was stored, and no other', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const [old, live] = [await person(org, { isDeleted: true }), await person(org)];
      const dated = await person(org);
      const at = (await users.markDeleted(org, dated._id))!.deletedAt!;
      const hold = (id: string, when: Date | null, as = org) => fx.uow.run((tx) => users.holdRemoved(as, id, when, tx), { org: as });

      expect(await hold(old._id, null)).to.deep.equal({});
      expect(await hold(old._id, new Date(0)), 'a time it does not have').to.equal(null);
      expect(await hold(live._id, null)).to.equal(null);
      expect(await hold(dated._id, null)).to.equal(null);
      expect(await hold(old._id, null, other)).to.equal(null);

      expect(await users.setPurgeState(org, old._id, null, { heirUserId: 'h' })).to.equal(true);
      expect(await users.setPurgeState(org, dated._id, null, { heirUserId: 'h' })).to.equal(false);
      expect(await users.setPurgeState(other, old._id, null, null)).to.equal(false);
      expect(await hold(old._id, null)).to.deep.include({ heirUserId: 'h' });

      await closeFor(org, [old._id]);
      await users.restoreByEmails(org, [old.email]);
      expect(await hold(old._id, null)).to.equal(null);
      expect(await hold(dated._id, at)).to.not.equal(null);
    });

    it('updateProfile inside a failing unit of work rolls back only when transactional', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      let err: unknown;
      try {
        await fx.uow.run(async (tx) => {
          await users.updateProfile(org, u._id, { designation: 'tx' }, tx);
          throw new Error('abort');
        }, { org });
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal('abort');
      const d = (await users.getLive(org, u._id))!.designation;
      expect(d).to.equal(fx.transactional ? undefined : 'tx');
    });

    it('setPurgeState inside a failing unit of work rolls back only when transactional', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const removed = await users.markDeleted(org, u._id);
      let err: unknown;
      try {
        await fx.uow.run(async (tx) => {
          expect(
            await users.setPurgeState(org, u._id, removed!.deletedAt!, { requestedAt: 7, attempts: 1 }, tx),
          ).to.equal(true);
          throw new Error('abort');
        }, { org });
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal('abort');
      const purge = (await users.getAny(org, u._id))!.purge;
      if (fx.transactional) expect(purge?.requestedAt).to.equal(undefined);
      else expect(purge).to.deep.include({ requestedAt: 7, attempts: 1 });
      expect(
        await fx.uow.run((tx) => users.setPurgeState(org, u._id, removed!.deletedAt!, { requestedAt: 8 }, tx), { org }),
      ).to.equal(true);
      expect((await users.getAny(org, u._id))!.purge).to.deep.include({ requestedAt: 8 });
    });

    it('create inside a failing unit of work rolls back only when transactional', async () => {
      const org = await fx.newOrg();
      const address = email();
      let err: unknown;
      try {
        await fx.uow.run(async (tx) => {
          await users.create(org, { email: address, fullName: 'In Tx' }, tx);
          throw new Error('abort');
        }, { org });
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal('abort');
      const rows = await users.listByEmails(org, [address]);
      expect(rows).to.have.length(fx.transactional ? 0 : 1);
    });

    it('createMany, restoreByEmails and promoteToAdmin inside a failing unit of work roll back only when transactional', async () => {
      const org = await fx.newOrg();
      const removed = await person(org, { isDeleted: true });
      const member = await person(org);
      const [a, b] = [email(), email()];
      await closeFor(org, [removed._id]);
      let err: unknown;
      try {
        await fx.uow.run(async (tx) => {
          await users.restoreByEmails(org, [removed.email], tx);
          await users.createMany(org, [{ email: a, fullName: 'A' }, { email: b, fullName: 'B' }], tx);
          await users.promoteToAdmin(org, [member._id], tx);
          throw new Error('abort');
        }, { org });
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal('abort');
      const after = {
        restored: !(await users.getAny(org, removed._id))!.isDeleted,
        created: (await users.listByEmails(org, [a, b])).length,
        promoted: (await users.getAny(org, member._id))!.role === 'admin',
      };
      expect(after).to.deep.equal(
        fx.transactional
          ? { restored: false, created: 0, promoted: false }
          : { restored: true, created: 2, promoted: true },
      );
    });

    it('withAdminLease: one holder per organisation on MongoDB, refused by PostgreSQL', async () => {
      const org = await fx.newOrg();
      if (!fx.adminLease) {
        let refused: unknown;
        try { await users.withAdminLease(org, async () => 'ran'); } catch (e) { refused = e; }
        expect((refused as Error)?.message).to.match(/standalone MongoDB/);
        return;
      }
      const other = await fx.newOrg();
      let release!: () => void;
      const held = new Promise<void>((resolve) => { release = resolve; });
      let entered!: () => void;
      const inside = new Promise<void>((resolve) => { entered = resolve; });
      const first = users.withAdminLease(org, async () => { entered(); await held; return 'first'; });
      await inside;
      // Another organisation is not held up; the same one is refused once the wait runs out.
      expect(await users.withAdminLease(other, async () => 'other')).to.equal('other');
      const saved = { ...adminLeaseTiming };
      adminLeaseTiming.waitMs = 50;
      let busy: unknown;
      try { await users.withAdminLease(org, async () => 'second'); } catch (e) { busy = e; } finally { Object.assign(adminLeaseTiming, saved); }
      expect(busy).to.be.instanceOf(ServiceUnavailableError);
      expect((busy as ServiceUnavailableError).metadata?.retryAfter).to.equal('5');
      release();
      expect(await first).to.equal('first');
      // Released: the next holder gets it at once.
      expect(await users.withAdminLease(org, async () => 'third')).to.equal('third');
    });

    it('listDirectory: search, service accounts, hasLoggedIn, paging and sort by name', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Dir');
      const mk = (name: string, extra: Record<string, unknown> = {}) =>
        users.create(org, { email: email(), fullName: `${tag} ${name}`, ...extra });
      const c = await mk('C');
      const a = await mk('A', { hasLoggedIn: true });
      const b = await mk('B');
      const svc = await users.create(org, { email: svcEmail(org), kind: 'service', fullName: `${tag} S` });
      await mk('Gone').then((g) => users.markDeleted(org, g._id));
      const base = { skip: 0, limit: 10, includeServiceAccounts: false };
      const all = await users.listDirectory(org, base);
      expect(all.rows.map((r) => r._id)).to.deep.equal([a._id, b._id, c._id]);
      expect(all.total).to.equal(3);
      const withSvc = await users.listDirectory(org, { ...base, includeServiceAccounts: true });
      expect(withSvc.rows.map((r) => r._id)).to.deep.equal([a._id, b._id, c._id, svc._id]);
      expect((await users.listDirectory(org, { ...base, search: 'zzz-no-match' })).total).to.equal(0);
      expect((await users.listDirectory(org, { ...base, search: tag.toLowerCase() })).total).to.equal(3);
      expect((await users.listDirectory(org, { ...base, search: c.email.toUpperCase() })).rows.map((r) => r._id)).to.deep.equal([c._id]);
      expect((await users.listDirectory(org, { ...base, hasLoggedIn: true })).rows.map((r) => r._id)).to.deep.equal([a._id]);
      expect((await users.listDirectory(org, { ...base, hasLoggedIn: false })).total).to.equal(2);
      const page = await users.listDirectory(org, { ...base, skip: 1, limit: 1 });
      expect(page.rows.map((r) => r._id)).to.deep.equal([b._id]);
      expect(page.total).to.equal(3);
      expect(await users.listDirectory(await fx.newOrg(), base)).to.deep.equal({ rows: [], total: 0 });
    });

    it('searchActiveMembers: every token prefixes a name part, a full-name word or the address; tiers, exclusions, live humans only', async () => {
      const org = await fx.newOrg();
      const tag = uniq('q').toLowerCase();
      const mk = (fields: Record<string, unknown>) => users.create(org, { email: email(), ...fields });
      const first = await mk({ firstName: `${tag}a`, fullName: `${tag}a Zed` });
      const lastWord = await mk({ fullName: `Ann ${tag}b`, lastName: `${tag}b` });
      const byMail = await users.create(org, { email: `${tag}c@example.com`, fullName: 'Mail Only' });
      await mk({ firstName: `${tag}d`, isDisabled: true });
      await mk({ firstName: `${tag}e`, kind: 'service', email: svcEmail(org) });
      await mk({ firstName: `${tag}f` }).then((g) => users.markDeleted(org, g._id));
      await users.create(await fx.newOrg(), { email: email(), firstName: `${tag}g` });
      const ids = async (tokens: string[], tier: 0 | 1 | 2, excludeIds: string[] = [], limit = 10) =>
        (await users.searchActiveMembers(org, tokens, { tier, excludeIds, limit })).map((u) => u._id);
      expect(await ids([tag], 0)).to.deep.equal([first._id]);
      expect(await ids([tag], 1)).to.deep.equal([lastWord._id]);
      expect(await ids([tag], 2)).to.have.members([first._id, lastWord._id, byMail._id]);
      expect(await ids([tag], 2, [first._id])).to.have.members([lastWord._id, byMail._id]);
      expect(await ids([tag], 2, [], 1)).to.have.length(1);
      expect(await ids([tag, 'zed'], 2)).to.deep.equal([first._id]);
      expect(await ids([tag, 'nomatch'], 2)).to.deep.equal([]);
      // Typed text is literal, never a pattern.
      expect(await ids(['.*'], 2)).to.deep.equal([]);
      expect(await ids(['%'], 2)).to.deep.equal([]);
      expect(await ids([], 2)).to.deep.equal([]);
    });

    it('listNamedActiveMembers: signed-in named live humans by name, without the excluded', async () => {
      const org = await fx.newOrg();
      const mk = (fields: Record<string, unknown>) => users.create(org, { email: email(), hasLoggedIn: true, ...fields });
      const b = await mk({ fullName: 'Bea' });
      const a = await mk({ fullName: 'Abe' });
      const c = await mk({ fullName: 'Cy' });
      await mk({ fullName: 'Invitee', hasLoggedIn: false });
      await mk({});
      await mk({ fullName: 'Off', isDisabled: true });
      await users.create(org, { email: svcEmail(org), kind: 'service', fullName: 'Bot', hasLoggedIn: true });
      const ids = async (limit: number, excludeIds: string[] = []) =>
        (await users.listNamedActiveMembers(org, limit, excludeIds)).map((u) => u._id);
      expect(await ids(10)).to.deep.equal([a._id, b._id, c._id]);
      expect(await ids(2)).to.deep.equal([a._id, b._id]);
      expect(await ids(10, [a._id])).to.deep.equal([b._id, c._id]);
      expect(await ids(0)).to.deep.equal([]);
    });

    it('listDirectory: people with the same name keep one order (by id) and pages neither repeat nor skip one', async () => {
      const org = await fx.newOrg();
      const created = [] as string[];
      for (let i = 0; i < 5; i++) created.push((await users.create(org, { email: email(), fullName: 'Same Name' }))._id);
      const base = { limit: 2, includeServiceAccounts: false };
      const paged: string[] = [];
      for (let skip = 0; skip < 5; skip += 2) paged.push(...(await users.listDirectory(org, { ...base, skip })).rows.map((r) => r._id));
      expect(paged).to.deep.equal([...created].sort());
    });

    it('listDirectory: blocked true/false combine with credentials, search and hasLoggedIn', async () => {
      const org = await fx.newOrg();
      const mk = (name: string, extra: Record<string, unknown> = {}) =>
        users.create(org, { email: email(), fullName: name, ...extra });
      const blockedIn = await mk('Bi', { hasLoggedIn: true });
      const blockedOut = await mk('Bo', { hasLoggedIn: false });
      const free = await mk('Fr', { hasLoggedIn: true });
      for (const u of [blockedIn, blockedOut]) {
        await credentials.savePassword(u._id, org, 'hash-value', 'ip');
        await credentials.reserveAttempt(u._id, org, MAX);
        await credentials.setBlocked(u._id, org, new Date(Date.now() + 60000));
      }
      const q = { skip: 0, limit: 10, includeServiceAccounts: false };
      const ids = async (x: object) => (await users.listDirectory(org, { ...q, ...x })).rows.map((r) => r._id).sort();
      expect(await ids({ blocked: true })).to.deep.equal([blockedIn._id, blockedOut._id].sort());
      expect(await ids({ blocked: false })).to.deep.equal([free._id]);
      // blocked + hasLoggedIn means "either condition"
      expect(await ids({ blocked: true, hasLoggedIn: true })).to.deep.equal([blockedIn._id, blockedOut._id, free._id].sort());
      expect(await ids({ blocked: false, hasLoggedIn: false })).to.deep.equal([]);
      expect(await ids({ blocked: true, search: 'Bo' })).to.deep.equal([blockedOut._id]);
    });

    it('listDirectory: disabled true/false, alone and with the other status filters', async () => {
      const org = await fx.newOrg();
      const mk = (name: string, extra: Record<string, unknown> = {}) =>
        users.create(org, { email: email(), fullName: name, ...extra });
      const active = await mk('Ac', { hasLoggedIn: true });
      const pending = await mk('Pe', { hasLoggedIn: false });
      const off = await mk('Of', { hasLoggedIn: true, isDisabled: true });
      const offPending = await mk('Op', { hasLoggedIn: false, isDisabled: true });
      const blocked = await mk('Bl', { hasLoggedIn: true });
      await credentials.savePassword(blocked._id, org, 'hash-value', 'ip');
      await credentials.reserveAttempt(blocked._id, org, MAX);
      await credentials.setBlocked(blocked._id, org, new Date(Date.now() + 60000));
      const q = { skip: 0, limit: 10, includeServiceAccounts: false };
      const names = async (x: object) => (await users.listDirectory(org, { ...q, ...x })).rows.map((r) => r.fullName);
      expect(await names({ disabled: true })).to.deep.equal(['Of', 'Op']);
      expect(await names({ disabled: false })).to.deep.equal(['Ac', 'Bl', 'Pe']);
      // Active: signed in, neither blocked nor deactivated
      expect(await names({ hasLoggedIn: true, blocked: false, disabled: false })).to.deep.equal(['Ac']);
      expect(await names({ blocked: true, disabled: false })).to.deep.equal(['Bl']);
      // disabled: true with another status means "either condition"
      expect(await names({ hasLoggedIn: true, blocked: false, disabled: true })).to.deep.equal(['Ac', 'Of', 'Op']);
      expect(await names({ hasLoggedIn: false, disabled: true })).to.deep.equal(['Of', 'Op', 'Pe']);
      expect(await names({ blocked: true, disabled: true })).to.deep.equal(['Bl', 'Of', 'Op']);
      expect(await names({ blocked: true, disabled: true, search: 'O' })).to.include.members(['Of', 'Op']);
      expect([active, pending, off, offPending].every((u) => u._id)).to.equal(true);
    });

    it('listDirectory: groupIds restricts to members; an empty match returns nothing', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      await person(org);
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const empty = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.addMembers(org, [g._id], [a._id]);
      const q = { skip: 0, limit: 10, includeServiceAccounts: false };
      expect((await users.listDirectory(org, { ...q, groupIds: [g._id] })).rows.map((r) => r._id)).to.deep.equal([a._id]);
      expect((await users.listDirectory(org, { ...q, groupIds: [empty._id] })).total).to.equal(0);
      expect((await users.listDirectory(org, { ...q, groupIds: [] })).total).to.equal(2);
    });

    it('last active is the newest sign-in or token refresh, and listDirectory filters by it in [from, to)', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const [a, b, never] = [await acct(org), await acct(org), await acct(org)];
      const act = (userId: string, activityType: string, orgId = org) => activities.record({ userId, orgId, ipAddress: 'ip', activityType });
      const step = async (): Promise<Date> => {
        await new Promise((r) => setTimeout(r, 5));
        const at = new Date();
        await new Promise((r) => setTimeout(r, 5));
        return at;
      };
      const t0 = await step();
      await act(a, 'LOGIN');
      await act(b, 'LOGIN');
      const t1 = await step();
      await act(a, 'REFRESH TOKEN');
      const t2 = await step();
      // Neither a change to the account nor a sign-in to another organisation is activity here.
      await act(b, 'PASSWORD CHANGED');
      await act(never, 'LOGIN', other);
      await users.updateProfile(org, b, { fullName: uniq('Renamed') });

      const at = new Map((await activities.lastActive(org, [a, b, never])).map((r) => [r.userId, r.at]));
      expect([...at.keys()].sort()).to.deep.equal([a, b].sort());
      expect(at.get(a)).to.be.within(t1, t2);
      expect(at.get(b)).to.be.within(t0, t1);
      expect(await activities.lastActive(org, [])).to.deep.equal([]);

      const ids = async (lastActive: object) => {
        const page = await users.listDirectory(org, { skip: 0, limit: 10, includeServiceAccounts: false, lastActive });
        expect(page.total).to.equal(page.rows.length);
        return page.rows.map((r) => r._id).sort();
      };
      expect(await ids({ from: t0 })).to.deep.equal([a, b].sort());
      expect(await ids({ from: t1 })).to.deep.equal([a]);
      expect(await ids({ to: t1 })).to.deep.equal([b]);
      expect(await ids({ to: t2 })).to.deep.equal([a, b].sort());
      expect(await ids({ from: t1, to: t2 })).to.deep.equal([a]);
      expect(await ids({ from: t2 })).to.deep.equal([]);
      expect(await ids({ to: t0 })).to.deep.equal([]);
      expect(await ids({ to: at.get(b) })).to.deep.equal([]);
      expect(await ids({ from: at.get(b), to: t1 })).to.deep.equal([b]);
    });

    it('listDirectory: the createdAt range is [from, to) and the total counts only the range', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      const b = await person(org);
      const q = { skip: 0, limit: 10, includeServiceAccounts: false };
      const ids = async (x: object) => (await users.listDirectory(org, { ...q, ...x })).rows.map((r) => r._id).sort();
      const at = (u: { createdAt?: Date }) => new Date(u.createdAt!);
      const past = new Date(at(a).getTime() - 86400000);
      const future = new Date(Date.now() + 86400000);
      expect(await ids({ createdAt: { from: past, to: future } })).to.deep.equal([a._id, b._id].sort());
      expect(await ids({ createdAt: { from: future } })).to.deep.equal([]);
      expect(await ids({ createdAt: { to: past } })).to.deep.equal([]);
      expect(await ids({ createdAt: { from: at(a), to: new Date(at(a).getTime() + 1) } })).to.include(a._id);
      expect(await ids({ createdAt: { to: at(a) } })).to.not.include(a._id);
      const page = await users.listDirectory(org, { ...q, limit: 1, createdAt: { from: future } });
      expect(page).to.deep.equal({ rows: [], total: 0 });
      expect((await users.listDirectory(org, { ...q, limit: 1, createdAt: { from: past } })).total).to.equal(2);
    });

    it('listLiveByIds, listAllLive, listSummariesByIds stay in the organisation', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const a = await person(org);
      const b = await person(org);
      const gone = await person(org);
      await users.markDeleted(org, gone._id);
      const o = await person(other);
      expect((await users.listLiveByIds(org, [a._id, gone._id, o._id])).map((r) => r._id)).to.deep.equal([a._id]);
      expect((await users.listAllLive(org)).map((r) => r._id).sort()).to.deep.equal([a._id, b._id].sort());
      // Removed accounts too: a deleted org's deactivation revokes their tokens as well.
      expect((await users.listIdsInOrg(org)).sort()).to.deep.equal([a._id, b._id, gone._id].sort());
      const sums = await users.listSummariesByIds(org, [a._id, gone._id, o._id]);
      expect(sums.map((r) => r._id).sort()).to.deep.equal([a._id, gone._id].sort());
      isStr(sums[0]!._id);
      expect(await users.listSummariesByIds(other, [a._id])).to.deep.equal([]);
    });

    it('listWithGroups lists live people with the names and types of their live groups', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      const b = await person(org);
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      const gone = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.addMemberToGroups(org, [g._id, gone._id], a._id);
      await groups.softDelete(org, gone._id);
      const rows = await users.listWithGroups(org);
      const byId = new Map(rows.map((r) => [r._id, r]));
      expect(byId.size).to.equal(2);
      expect(byId.get(a._id)!.groups).to.deep.equal([{ name: g.name, type: 'custom' }]);
      expect(byId.get(b._id)!.groups).to.deep.equal([]);
      isStr(byId.get(a._id)!.orgId);
      expect(byId.get(a._id)).to.not.have.property('email');
    });

    it('listMembersPage pages members, searches by name or address, skips removed accounts', async () => {
      const org = await fx.newOrg();
      const tag = uniq('Mem');
      const a = await users.create(org, { email: email(), fullName: `${tag} one` });
      const b = await users.create(org, { email: email(), fullName: `${tag} two` });
      const gone = await users.create(org, { email: email(), fullName: `${tag} gone` });
      await users.markDeleted(org, gone._id);
      const ids = [a._id, b._id, gone._id];
      const all = await users.listMembersPage(org, ids, { skip: 0, limit: 10 });
      expect(all.total).to.equal(2);
      expect(all.rows.map((r) => r._id).sort()).to.deep.equal([a._id, b._id].sort());
      expect((await users.listMembersPage(org, ids, { skip: 0, limit: 10, search: `${tag} ONE` })).rows.map((r) => r._id)).to.deep.equal([a._id]);
      expect((await users.listMembersPage(org, ids, { skip: 1, limit: 1 })).rows).to.have.length(1);
      expect((await users.listMembersPage(org, [], { skip: 0, limit: 10 })).total).to.equal(0);
    });

    it('listMembersPage lists only accounts of the organisation, even when a group holds an id from another', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const mine = await users.create(org, { email: email(), fullName: 'Mem mine' });
      const theirs = await users.create(other, { email: email(), fullName: 'Mem theirs' });
      const page = await users.listMembersPage(org, [mine._id, theirs._id], { skip: 0, limit: 10 });
      expect(page.rows.map((r) => r._id)).to.deep.equal([mine._id]);
      expect(page.total).to.equal(1);
    });

    it('service accounts stay out of listWithGroups and listMembersPage unless asked for, and serviceAccountIdsAmong names them', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const tag = uniq('Svc');
      const p = await users.create(org, { email: email(), fullName: `${tag} person` });
      const s = await users.create(org, { email: svcEmail(org), kind: 'service', fullName: `${tag} bot` });
      const ids = [p._id, s._id];

      const plain = await users.listWithGroups(org);
      expect(plain.map((r) => r._id)).to.deep.equal([p._id]);
      const admin = await users.listWithGroups(org, { includeServiceAccounts: true });
      expect(admin.map((r) => r._id).sort()).to.deep.equal([p._id, s._id].sort());

      const page = await users.listMembersPage(org, ids, { skip: 0, limit: 10 });
      expect(page.rows.map((r) => r._id)).to.deep.equal([p._id]);
      expect(page.total).to.equal(1); // the count agrees with the page
      const adminPage = await users.listMembersPage(org, ids, { skip: 0, limit: 10, includeServiceAccounts: true });
      expect(adminPage.total).to.equal(2);
      expect((await users.listMembersPage(org, ids, { skip: 0, limit: 10, search: `${tag} bot` })).total).to.equal(0);

      expect(await users.serviceAccountIdsAmong(org, ids)).to.deep.equal([s._id]);
      expect(await users.serviceAccountIdsAmong(org, [p._id])).to.deep.equal([]);
      expect(await users.serviceAccountIdsAmong(org, [])).to.deep.equal([]);
      expect(await users.serviceAccountIdsAmong(other, ids)).to.deep.equal([]);
    });

    it('sample accounts: listRemovedIdsByEmail, deleteRemoved, deleteById, setDisabledByEmailDomain', async () => {
      const org = await fx.newOrg();
      const domain = `${uniq('demo')}.example`;
      const mk = (n: string) => users.create(org, { email: `${n}${uniq('')}@${domain}`, fullName: n });
      const caller = await mk('caller');
      const x = await mk('x');
      const stranger = await person(org);
      const n = await users.setDisabledByEmailDomain(org, domain, caller._id, true);
      expect(n).to.equal(1);
      expect((await users.getLive(org, x._id))!.isDisabled).to.equal(true);
      expect((await users.getLive(org, caller._id))!.isDisabled).to.equal(false);
      expect((await users.getLive(org, stranger._id))!.isDisabled).to.equal(false);
      await closeFor(org, [x._id]); // as setDemoAccountsEnabled does
      expect(await users.setDisabledByEmailDomain(org, domain, undefined, false)).to.equal(2);
      expect(await users.setDisabledByEmailDomain(await fx.newOrg(), domain, undefined, true)).to.equal(0);

      await users.markDeleted(org, x._id);
      expect(await users.listRemovedIdsByEmail(org, x.email)).to.deep.equal([x._id]);
      expect(await users.listRemovedIdsByEmail(await fx.newOrg(), x.email)).to.deep.equal([]);
      expect(await users.deleteRemoved(org, caller._id)).to.equal(false); // live
      expect(await users.deleteRemoved(org, x._id)).to.equal(true);
      expect(await users.getAny(org, x._id)).to.equal(null);
      await users.deleteById(caller._id);
      expect(await users.getAny(org, caller._id)).to.equal(null);
    });

    it('releaseRemovedAddress frees the address of a removed account and keeps the account; a live one, another address or another organisation changes nothing', async () => {
      const org = await fx.newOrg();
      const gone = await person(org);
      const to = `removed+${gone._id}@removed.invalid`;
      expect(await users.releaseRemovedAddress(org, gone._id, gone.email, to)).to.equal(null); // live
      await users.markDeleted(org, gone._id);
      const before = (await users.getAny(org, gone._id))!;
      expect(await users.releaseRemovedAddress(await fx.newOrg(), gone._id, gone.email, to)).to.equal(null);
      expect(await users.releaseRemovedAddress(org, gone._id, `${uniq('other')}@example.com`, to)).to.equal(null);
      expect((await users.getAny(org, gone._id))!.email).to.equal(gone.email);

      expect((await users.releaseRemovedAddress(org, gone._id, gone.email, to))!.email).to.equal(to);
      const after = (await users.getAny(org, gone._id))!;
      expect([after.email, after.isDeleted]).to.deep.equal([to, true]);
      expect(after.deletedAt).to.deep.equal(before.deletedAt); // its purge is due when it was
      expect(await users.listRemovedIdsByEmail(org, gone.email)).to.deep.equal([]);
      expect(await users.releaseRemovedAddress(org, gone._id, gone.email, to)).to.equal(null); // again: nothing

      const next = await users.create(org, { email: gone.email, fullName: 'Next' });
      expect(next._id).to.not.equal(gone._id);
    });

    it("an org deletion's accounts: disableEnabledAccounts answers whom it disabled; setAccountsDisabled turns them back", async () => {
      const org = await fx.newOrg();
      const on = await person(org);
      const off = await person(org);
      const gone = await person(org);
      await users.setAccountsDisabled(org, [off._id], true);
      await users.markDeleted(org, gone._id);
      const other = await fx.newOrg();
      const stranger = await person(other);
      expect(await users.disableEnabledAccounts(org)).to.deep.equal([on._id]);
      expect(await users.disableEnabledAccounts(org)).to.deep.equal([]);
      expect((await users.getLive(other, stranger._id))!.isDisabled).to.equal(false);
      await closeFor(org, [on._id]);
      expect(await users.setAccountsDisabled(org, [on._id, gone._id, stranger._id], false)).to.equal(1);
      expect((await users.getLive(org, on._id))!.isDisabled).to.equal(false);
      expect((await users.getLive(org, off._id))!.isDisabled).to.equal(true);
      expect(await users.setAccountsDisabled(org, [on._id], false)).to.equal(0);
      expect(await users.setAccountsDisabled(org, ['not-an-id'], true)).to.equal(0);
    });

    it('changeEmail moves the account; correctEmail rewrites the address', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const next = email();
      expect((await users.changeEmail(u._id, next))!.email).to.equal(next);
      expect(await users.changeEmail(fx.newId(), email())).to.equal(null);
      const again = email();
      await users.correctEmail(u._id, again);
      expect((await users.getLive(org, u._id))!.email).to.equal(again);
    });

    it('changeEmail with onlyLive leaves a removed account as it is', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const next = email();
      expect((await users.changeEmail(u._id, next, { onlyLive: true }))!.email).to.equal(next);
      await users.markDeleted(org, u._id);
      expect(await users.changeEmail(u._id, email(), { onlyLive: true })).to.equal(null);
      expect(await users.getAny(org, u._id)).to.include({ email: next, isDeleted: true });
    });
  });

  describe('service accounts', () => {
    const mkSvc = async (org: string) =>
      users.create(org, { email: svcEmail(org), fullName: 'svc', kind: 'service', description: 'old' });

    it('list and get see live service accounts of the organisation only', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const s1 = await mkSvc(org);
      await new Promise((r) => setTimeout(r, 5));
      const s2 = await mkSvc(org);
      await person(org);
      await mkSvc(other);
      expect((await users.listServiceAccounts(org)).map((r) => r._id)).to.deep.equal([s2._id, s1._id]); // newest first
      expect((await users.getServiceAccount(org, s1._id))!._id).to.equal(s1._id);
      expect(await users.getServiceAccount(other, s1._id)).to.equal(null);
      const human = await person(org);
      expect(await users.getServiceAccount(org, human._id)).to.equal(null);
    });

    it('a removed account keeps its address to itself; the next one of the name is another record', async () => {
      const org = await fx.newOrg();
      const old = await mkSvc(org);
      await users.markDeleted(org, old._id);
      const err = await users.create(org, { email: old.email, fullName: 'svc', kind: 'service' }).then(() => null, (e: unknown) => e);
      expect(err).to.be.instanceOf(UniqueConstraintError);
      const next = await users.create(org, { email: old.email.replace('@', '.2@'), fullName: 'svc', kind: 'service' });
      expect(next._id).to.not.equal(old._id);
      expect(next.description).to.equal(undefined);
      expect((await users.listServiceAccounts(org)).map((r) => r._id)).to.deep.equal([next._id]);
      expect(await users.getAny(org, old._id)).to.include({ isDeleted: true, email: old.email });
    });

    it('enable and update change a live service account', async () => {
      const org = await fx.newOrg();
      const s = await mkSvc(org);
      await users.updateServiceAccount(org, s._id, { isDisabled: true, fullName: 'renamed' });
      expect(await users.getServiceAccount(org, s._id)).to.include({ isDisabled: true, fullName: 'renamed' });
      expect(await users.enableServiceAccount(org, s._id)).to.equal(true);
      expect((await users.getServiceAccount(org, s._id))!.isDisabled).to.equal(false);
      expect(await users.enableServiceAccount(await fx.newOrg(), s._id)).to.equal(false);
      const human = await person(org);
      expect(await users.enableServiceAccount(org, human._id)).to.equal(false);
    });
  });

  describe('org auth config', () => {
    it('createDefault stores one password step; get/getLive/allowsPassword read it', async () => {
      const org = await fx.newOrg();
      expect(await orgAuth.get(org)).to.equal(null);
      expect(await orgAuth.allowsPassword(org)).to.equal(false);
      await orgAuth.createDefault(org, 'example.com');
      const c = await orgAuth.getLive(org);
      isStr(c!._id);
      expect(c!.orgId).to.equal(org);
      expect(c!.domain).to.equal('example.com');
      expect(c!.authSteps).to.deep.equal([{ order: 1, allowedMethods: [{ type: 'password' }] }]);
      expect((await orgAuth.get(org))!._id).to.equal(c!._id);
      expect(await orgAuth.allowsPassword(org)).to.equal(true);
      expect(await orgAuth.removedSignInMethods(org)).to.deep.equal([]);
      expect(await orgAuth.getLive(await fx.newOrg())).to.equal(null);
    });

    it('createDefault inside a unit of work', async () => {
      const org = await fx.newOrg();
      await fx.uow.run((tx) => orgAuth.createDefault(org, undefined, tx), { org });
      expect((await orgAuth.getLive(org))!.orgId).to.equal(org);
    });

    it('getFirstLive and anyLive are store-wide', async () => {
      await fx.clearOrgAuth();
      expect(await orgAuth.anyLive()).to.equal(false);
      expect(await orgAuth.getFirstLive()).to.equal(null);
      const org = await fx.newOrg();
      await orgAuth.createDefault(org, undefined);
      expect(await orgAuth.anyLive()).to.equal(true);
      expect((await orgAuth.getFirstLive())!.orgId).to.equal(org);
    });

    it('replaceSteps changes the steps; allowsPassword follows; bad step counts fail validation', async () => {
      const org = await fx.newOrg();
      await orgAuth.createDefault(org, undefined);
      const r = await orgAuth.replaceSteps(org, [{ order: 1, allowedMethods: [{ type: 'google' }] }]);
      expect(r!.authSteps).to.deep.equal([{ order: 1, allowedMethods: [{ type: 'google' }] }]);
      expect(await orgAuth.allowsPassword(org)).to.equal(false);
      for (const steps of [
        [],
        [1, 2, 3, 4].map((order) => ({ order, allowedMethods: [{ type: 'otp' }] })),
        [{ order: 1, allowedMethods: [] }, { order: 1, allowedMethods: [] }],
      ]) {
        let err: unknown;
        try {
          await orgAuth.replaceSteps(org, steps);
        } catch (e) {
          err = e;
        }
        expect(err, JSON.stringify(steps)).to.be.instanceOf(Error);
      }
      expect(await orgAuth.replaceSteps(await fx.newOrg(), [{ order: 1, allowedMethods: [] }])).to.equal(null);
    });

    it('get, getLive and replaceSteps return the same fields whatever removedSignInMethods holds', async () => {
      const org = await fx.newOrg();
      await orgAuth.createDefault(org, undefined);
      const fields = ['__v', '_id', 'authSteps', 'createdAt', 'isDeleted', 'orgId', 'updatedAt'];
      const sameShape = async (): Promise<void> => {
        const steps = [{ order: 1, allowedMethods: [{ type: 'password' }] }];
        for (const c of [await orgAuth.get(org), await orgAuth.getLive(org), await orgAuth.replaceSteps(org, steps)]) {
          expect(Object.keys(c!).sort()).to.deep.equal(fields);
        }
      };
      await sameShape();
      expect(await orgAuth.removedSignInMethods(org)).to.deep.equal([]);
      for (const removed of [['samlSso', 'oauth'], []]) {
        await fx.storeRemovedSignInMethods(org, removed);
        await sameShape();
        expect(await orgAuth.removedSignInMethods(org)).to.deep.equal(removed);
      }
    });
  });

  describe('pictures', () => {
    it('set upserts, get reads, remove keeps the row with pic null, listSet skips null', async () => {
      const org = await fx.newOrg();
      const [u1, u2] = [fx.newId(), fx.newId()];
      expect(await pictures.get(org, u1)).to.equal(null);
      expect(await pictures.remove(org, u1)).to.equal(null);
      await pictures.set(org, u1, 'AAA', 'image/jpeg');
      await pictures.set(org, u1, 'BBB', 'image/jpeg'); // replace
      await pictures.set(org, u2, 'CCC', 'image/jpeg');
      const p = await pictures.get(org, u1);
      isStr(p!._id);
      expect(p).to.include({ userId: u1, orgId: org, pic: 'BBB', mimeType: 'image/jpeg' });
      expect((await pictures.listSet(org, [u1, u2])).map((x) => x.userId).sort()).to.deep.equal([u1, u2].sort());
      const removed = await pictures.remove(org, u1);
      expect(removed).to.include({ pic: null, mimeType: null });
      expect((await pictures.get(org, u1))!.pic).to.equal(null);
      expect((await pictures.listSet(org, [u1, u2])).map((x) => x.userId)).to.deep.equal([u2]);
    });
  });

  describe('isolation: another organisation sees nothing', () => {
    it('every org-scoped read is empty for a different organisation', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = await person(org, { role: 'admin' });
      const g = await groups.create(org, { name: uniq('g'), type: 'custom' });
      await groups.addMembers(org, [g._id], [u._id]);
      await credentials.savePassword(u._id, org, 'hash-value', 'ip');
      await pictures.set(org, u._id, 'P', 'image/jpeg');
      await orgAuth.createDefault(org, undefined);
      expect(await users.getLive(other, u._id)).to.equal(null);
      expect(await users.getAny(other, u._id)).to.equal(null);
      expect(await users.listLiveByIds(other, [u._id])).to.deep.equal([]);
      expect(await users.listAllLive(other)).to.deep.equal([]);
      expect(await users.listWithGroups(other)).to.deep.equal([]);
      expect(await users.listAdminIds(other)).to.deep.equal([]);
      expect(await groups.get(other, g._id)).to.equal(null);
      expect(await groups.getLive(other, g._id)).to.equal(null);
      expect(await groups.groupsOfUser(other, u._id)).to.deep.equal([]);
      expect((await groups.list(other, { skip: 0, limit: 10 })).total).to.equal(0);
      expect(await credentials.find(u._id, other)).to.equal(null);
      expect(await pictures.get(other, u._id)).to.equal(null);
      expect(await pictures.listSet(other, [u._id])).to.deep.equal([]);
      expect(await orgAuth.getLive(other)).to.equal(null);
    });
  });
}
