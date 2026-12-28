/**
 * Contract of the hold on accounts and addresses used before (`libs/repositories/user/push-hold.ts`), the same on every
 * identity store: which hold each write of an account leaves, which addresses are remembered, and when a removed account
 * may be switched on again.
 */
import { expect } from 'chai';
import type { UsedAddressRepository } from '../../../src/libs/repositories/used-address/types';
import type { UserRepository } from '../../../src/libs/repositories/user/types';
import { setActivityRepository, type ActivityRepository } from '../../../src/libs/repositories/activity';
import { setUsedAddressRepository } from '../../../src/libs/repositories/used-address';
import { setUserRepository } from '../../../src/libs/repositories/user';
import { confirmHold, listHolds } from '../../../src/modules/user_management/services/push-holds.service';

export interface PushState {
  hold: string | null;
  life: string | null;
  closedLife: string | null;
}

export interface PushHoldFixture {
  users: UserRepository;
  usedAddresses: UsedAddressRepository;
  activities: ActivityRepository;
  newOrg(): Promise<string>;
  /** Whether the database itself puts a hold on an account that a write switches off without naming one. */
  holdsEveryWrite: boolean;
  /** The three stored fields, read past the repository (it never returns them). */
  read(orgId: string, id: string): Promise<PushState>;
  /** Stores a hold past the repository, as a directory's suspension does. */
  suspendByDirectory(orgId: string, id: string, hold: string): Promise<void>;
  /** Makes the row as a failed lookup leaves it. */
  leaveUnchecked(orgId: string, id: string): Promise<void>;
  /** Makes the row as a release without holds left it: no hold and no life. */
  forgetHold(orgId: string, id: string): Promise<void>;
}

export function describePushHoldContract(fx: PushHoldFixture): void {
  const { users, usedAddresses } = fx;
  let n = 0;
  const email = (p = 'h'): string => `${p}${process.pid}x${Date.now()}x${n++}@example.com`;
  const person = (org: string, address = email(), extra: Record<string, unknown> = {}) =>
    users.create(org, { email: address, fullName: 'Held Person', ...extra });
  const EMPTY: PushState = { hold: null, life: null, closedLife: null };
  const close = async (org: string, ids: string[]): Promise<void> => {
    expect(await users.noteClosed(org, await users.prepareReturn(org, ids))).to.equal(true);
  };

  /** `work` with the service's own calls answered by this store. */
  const withService = async (work: () => Promise<void>): Promise<void> => {
    setUserRepository(users);
    setUsedAddressRepository(usedAddresses);
    setActivityRepository(fx.activities);
    try {
      await work();
    } finally {
      setUserRepository();
      setUsedAddressRepository();
      setActivityRepository();
    }
  };

  describe('hold on accounts and addresses used before', () => {
    it('a new account at a new address is not held', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      expect(await fx.read(org, u._id)).to.deep.equal(EMPTY);
    });

    it('a caller cannot write the hold, the life or the closed life', async () => {
      const org = await fx.newOrg();
      const forged = { pushHold: '', pushLife: 'x', pushClosedLife: 'x' };
      const u = await person(org, email(), forged);
      expect(await fx.read(org, u._id)).to.deep.equal(EMPTY);
      await users.updateProfile(org, u._id, { fullName: 'Renamed', ...forged });
      expect(await fx.read(org, u._id)).to.deep.equal(EMPTY);
      await users.markDeleted(org, u._id);
      const [due] = await users.prepareReturn(org, [u._id]);
      expect(due?.life).to.not.equal('x');
    });

    it('no read or write hands the fields out', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const seen = [
        u,
        await users.updateProfile(org, u._id, { fullName: 'Other' }),
        await users.changeEmail(u._id, email()),
        await users.markDeleted(org, u._id),
        await users.getAny(org, u._id),
        ...(await users.listByEmails(org, [(await users.getAny(org, u._id))!.email])),
      ];
      await close(org, [u._id]);
      seen.push(...(await users.restoreByEmails(org, [seen[4]!.email])), await users.getLive(org, u._id));
      for (const row of seen) {
        expect(row).to.not.equal(null);
        expect(Object.keys(row!).filter((k) => /push/i.test(k))).to.deep.equal([]);
      }
    });

    it('a removal makes the hold full with a new life and remembers the address', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.markDeleted(org, u._id);
      const s = await fx.read(org, u._id);
      expect(s.hold).to.equal('full');
      expect(s.life).to.be.a('string').and.not.equal('');
      expect(s.closedLife).to.equal(null);
      expect(await usedAddresses.usedAmong(org, [u.email.toUpperCase()])).to.deep.equal([u.email]);
      // a repeated removal of the removed account is the same removal
      await users.markDeleted(org, u._id);
      expect(await fx.read(org, u._id)).to.deep.equal(s);
    });

    it('leaving through a profile write is a removal too', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.updateProfile(org, u._id, { isDeleted: true, hasLoggedIn: false });
      const s = await fx.read(org, u._id);
      expect(s.hold).to.equal('full');
      expect(s.life).to.be.a('string');
      expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([u.email]);
    });

    it('a removal that is refused changes and remembers nothing', async () => {
      const org = await fx.newOrg();
      const admin = await person(org, email(), { role: 'admin' });
      expect(await users.markDeleted(org, admin._id, { onlyMember: true })).to.equal(null);
      expect(await fx.read(org, admin._id)).to.deep.equal(EMPTY);
      expect(await usedAddresses.usedAmong(org, [admin.email])).to.deep.equal([]);
    });

    it('a removed account comes back only once its life is closed, and stays held', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.markDeleted(org, u._id);
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      expect((await users.getAny(org, u._id))!.isDeleted).to.equal(true);

      const due = await users.prepareReturn(org, [u._id]);
      expect(due.map((d) => d.id)).to.deep.equal([u._id]);
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      expect(await users.noteClosed(org, due)).to.equal(true);
      expect(await users.prepareReturn(org, [u._id])).to.deep.equal([]); // closed already: a retry asks for nothing
      expect((await users.restoreByEmails(org, [u.email])).map((r) => r._id)).to.deep.equal([u._id]);
      const s = await fx.read(org, u._id);
      expect(s).to.deep.equal({ hold: 'full', life: due[0]!.life, closedLife: due[0]!.life });
    });

    it('each removal needs its own closing', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.markDeleted(org, u._id);
      const first = await users.prepareReturn(org, [u._id]);
      expect(await users.noteClosed(org, first)).to.equal(true);
      await users.restoreByEmails(org, [u.email]);
      await users.markDeleted(org, u._id);
      // an answer that arrives late, for the life before
      expect(await users.noteClosed(org, first)).to.equal(false);
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      const second = await users.prepareReturn(org, [u._id]);
      expect(second[0]!.life).to.not.equal(first[0]!.life);
    });

    it('an account removed before holds were stored is made full first', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.markDeleted(org, u._id);
      await fx.forgetHold(org, u._id);
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      await close(org, [u._id]);
      expect(await users.restoreByEmails(org, [u.email])).to.have.length(1);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('a suspension makes the hold full with a new life, and only a closed account is reinstated', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      expect(await users.suspend(await fx.newOrg(), u._id)).to.equal(false);
      expect(await users.suspend(org, u._id)).to.equal(true);
      const off = await fx.read(org, u._id);
      expect(off).to.deep.include({ hold: 'full', closedLife: null });
      expect(off!.life).to.be.a('string');
      expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([u.email]);
      // off already: the same suspension
      expect(await users.suspend(org, u._id)).to.equal(false);
      expect(await fx.read(org, u._id)).to.deep.equal(off);
      expect(await users.reinstate(org, u._id)).to.equal(false);
      // the switches for the whole organisation do not lift it either
      expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(0);
      expect(await users.setDisabledByEmailDomain(org, u.email.split('@')[1]!, undefined, false)).to.equal(0);
      expect((await users.getLive(org, u._id))!.isDisabled).to.equal(true);
      const due = await users.prepareReturn(org, [u._id]);
      expect(due).to.deep.equal([{ id: u._id, life: off!.life }]);
      expect(await users.noteClosed(await fx.newOrg(), due)).to.equal(false);
      expect(await users.noteClosed(org, due)).to.equal(true);
      expect(await users.reinstate(await fx.newOrg(), u._id)).to.equal(false);
      expect(await users.reinstate(org, u._id)).to.equal(true);
      expect((await users.getLive(org, u._id))!.isDisabled).to.not.equal(true);
      expect((await fx.read(org, u._id))!.hold).to.equal('full');
      expect(await users.reinstate(org, u._id)).to.equal(false);
    });

    it('an account suspended before holds were stored is made full first; the organisation switch itself lifts none', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      expect(await users.disableEnabledAccounts(org)).to.deep.equal([u._id]);
      const off = await fx.read(org, u._id);
      if (fx.holdsEveryWrite) {
        expect(off).to.deep.include({ hold: 'full', closedLife: null });
        expect(off.life).to.be.a('string');
        // Nobody is switched on before the graph was closed for the life they left.
        expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(0);
        expect(await fx.read(org, u._id)).to.deep.equal(off);
        expect((await users.getLive(org, u._id))!.isDisabled).to.equal(true);
        await close(org, [u._id]);
        expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(1);
        expect(await fx.read(org, u._id)).to.deep.equal({ hold: 'full', life: off.life, closedLife: off.life });
      } else {
        expect(off).to.deep.equal({ hold: null, life: null, closedLife: null });
        expect(await users.setAccountsDisabled(org, [u._id], false)).to.equal(1);
        expect(await fx.read(org, u._id)).to.deep.equal({ hold: null, life: null, closedLife: null });
      }
      expect((await users.getLive(org, u._id))!.isDisabled).to.equal(false);
      await users.disableEnabledAccounts(org);
      await fx.forgetHold(org, u._id);
      expect(await users.reinstate(org, u._id)).to.equal(false);
      const due = await users.prepareReturn(org, [u._id]);
      expect(due).to.have.length(1);
      expect(await users.noteClosed(org, due)).to.equal(true);
      expect(await users.reinstate(org, u._id)).to.equal(true);
    });

    it('a directory hold is made full with a new life before any other way back', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await fx.suspendByDirectory(org, u._id, 'directory:scim:ext-1');
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      await close(org, [u._id]);
      expect(await users.restoreByEmails(org, [u.email])).to.have.length(1);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('prepareReturn names only people switched off, of the organisation', async () => {
      const org = await fx.newOrg();
      const other = await fx.newOrg();
      const live = await person(org);
      const gone = await person(org);
      const foreign = await person(other);
      await users.markDeleted(org, gone._id);
      await users.markDeleted(other, foreign._id);
      const before = await fx.read(other, foreign._id);
      const due = await users.prepareReturn(org, [live._id, gone._id, foreign._id]);
      expect(due.map((d) => d.id)).to.deep.equal([gone._id]);
      expect(await users.noteClosed(org, [{ id: foreign._id, life: before.life! }])).to.equal(false);
      expect(await fx.read(other, foreign._id)).to.deep.equal(before);
      expect(await fx.read(org, live._id)).to.deep.equal(EMPTY);
    });

    it('a new account at an address used before is held', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      const address = old.email;
      await users.changeEmail(old._id, email('moved'));
      const next = await person(org, address);
      expect((await fx.read(org, next._id)).hold).to.equal('full');
      // ... in this organisation only
      const elsewhere = await usedAddresses.usedAmong(await fx.newOrg(), [address]);
      expect(elsewhere).to.deep.equal([]);
    });

    it('of a batch, only the accounts at used addresses are held', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      const used = old.email;
      await users.changeEmail(old._id, email('moved'));
      const made = await users.createMany(org, [{ email: used }, { email: email() }]);
      const holds = await Promise.all(made.map(async (m) => (await fx.read(org, m._id)).hold));
      expect(holds).to.deep.equal(['full', null]);
    });

    it('an address stays used after the account is erased', async () => {
      const org = await fx.newOrg();
      for (const erase of [
        (id: string, at: Date) => users.hardDeleteIfStillDeleted(org, id, at),
        (id: string) => users.deleteRemoved(org, id),
      ]) {
        const u = await person(org);
        const removed = await users.markDeleted(org, u._id);
        expect(await erase(u._id, removed!.deletedAt!)).to.equal(true);
        const next = await person(org, u.email);
        expect((await fx.read(org, next._id)).hold).to.equal('full');
      }
    });

    it('an address a removed account gives up is remembered, also one removed before addresses were', async () => {
      const org = await fx.newOrg();
      const released = (id: string): string => `removed+${id}@removed.invalid`;
      for (const older of [false, true]) {
        const u = await person(org);
        await users.markDeleted(org, u._id, older ? { undoCreate: true } : undefined); // undoCreate: no note, as older releases
        expect(await usedAddresses.usedAmong(org, [u.email])).to.have.length(older ? 0 : 1);
        expect(await users.releaseRemovedAddress(org, u._id, u.email, released(u._id))).to.not.equal(null);
        expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([u.email]);
        const next = await person(org, u.email);
        expect((await fx.read(org, next._id)).hold).to.equal('full');
      }
      // Nothing given up, nothing remembered: a live account, another address, another organisation.
      const live = await person(org);
      const gone = await person(org);
      await users.markDeleted(org, gone._id, { undoCreate: true });
      const other = email('other');
      expect(await users.releaseRemovedAddress(org, live._id, live.email, released(live._id))).to.equal(null);
      expect(await users.releaseRemovedAddress(org, gone._id, other, released(gone._id))).to.equal(null);
      const elsewhere = await fx.newOrg();
      expect(await users.releaseRemovedAddress(elsewhere, gone._id, gone.email, released(gone._id))).to.equal(null);
      expect(await usedAddresses.usedAmong(org, [live.email, gone.email, other])).to.deep.equal([]);
      expect(await usedAddresses.usedAmong(elsewhere, [gone.email])).to.deep.equal([]);
    });

    it('an address given back to its removed account stays remembered', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const to = `removed+${u._id}@removed.invalid`;
      await users.markDeleted(org, u._id, { undoCreate: true });
      await users.releaseRemovedAddress(org, u._id, u.email, to);
      expect((await users.releaseRemovedAddress(org, u._id, to, u.email))!.email).to.equal(u.email);
      expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([u.email]);
      expect(await users.listRemovedIdsByEmail(org, u.email)).to.deep.equal([u._id]);
    });

    it('undoing an account made by the same request remembers no address', async () => {
      const org = await fx.newOrg();
      const a = await person(org);
      await users.deleteById(a._id);
      const b = await person(org);
      await users.markDeleted(org, b._id, { undoCreate: true });
      expect(await users.deleteRemoved(org, b._id, { undoCreate: true })).to.equal(true);
      expect(await usedAddresses.usedAmong(org, [a.email, b.email])).to.deep.equal([]);
      expect((await fx.read(org, (await person(org, b.email))._id)).hold).to.equal(null);
    });

    it('a change of address looks the new one up and remembers the old one', async () => {
      const org = await fx.newOrg();
      for (const change of [
        (id: string, to: string) => users.changeEmail(id, to),
        (id: string, to: string) => users.correctEmail(id, to),
        (id: string, to: string) => users.updateProfile(org, id, { email: to }),
      ]) {
        const u = await person(org);
        const next = email('next');
        await change(u._id, next);
        expect(await fx.read(org, u._id)).to.deep.equal(EMPTY);
        expect(await usedAddresses.usedAmong(org, [u.email, next])).to.deep.equal([u.email]);
        await change(u._id, u.email); // their own old address, which somebody may have had since
        expect(await fx.read(org, u._id)).to.deep.equal({ ...EMPTY, hold: 'full' });
      }
    });

    it('writing the address an account already has changes nothing', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.changeEmail(u._id, u.email.toUpperCase());
      await users.correctEmail(u._id, u.email);
      await users.updateProfile(org, u._id, { email: u.email, fullName: 'Same Address' });
      expect(await fx.read(org, u._id)).to.deep.equal(EMPTY);
      expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([]);
    });

    it('address_change_keeps_full', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.markDeleted(org, u._id);
      await close(org, [u._id]);
      await users.restoreByEmails(org, [u.email]);
      const before = await fx.read(org, u._id);
      await users.changeEmail(u._id, email('new'));
      await users.updateProfile(org, u._id, { email: email('new') });
      expect(await fx.read(org, u._id)).to.deep.equal(before);
    });

    it('a directory hold remembers a change of address', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await fx.suspendByDirectory(org, u._id, 'directory:scim:ext-1');
      await users.changeEmail(u._id, email('new'));
      expect((await fx.read(org, u._id)).hold).to.equal('directory-moved:scim:ext-1');
      await users.changeEmail(u._id, email('new'));
      expect((await fx.read(org, u._id)).hold).to.equal('directory-moved:scim:ext-1');
    });

    it('first_join_from_directory_needs_no_confirmation, but is closed first: nothing shows that the account was never on', async () => {
      const org = await fx.newOrg();
      const u = await person(org, email(), { isDeleted: true });
      expect((await fx.read(org, u._id)).hold).to.equal('unchecked');
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      const [due] = await users.prepareReturn(org, [u._id]);
      expect(due?.id).to.equal(u._id);
      expect(await users.restoreByEmails(org, [u.email])).to.deep.equal([]);
      expect(await users.noteClosed(org, [due!])).to.equal(true);
      expect(await users.restoreByEmails(org, [u.email])).to.have.length(1);
      expect(await fx.read(org, u._id)).to.deep.equal({ hold: null, life: due!.life, closedLife: due!.life });
    });

    it('an address of a removed account counts as given up before anybody noted it, in its own organisation', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = await person(org);
      expect(await users.givenUpAmong(org, [u.email])).to.deep.equal([]);
      await users.markDeleted(org, u._id, { undoCreate: true });
      expect(await usedAddresses.usedAmong(org, [u.email])).to.deep.equal([]);
      expect(await users.givenUpAmong(org, [u.email.toUpperCase(), email()])).to.deep.equal([u.email]);
      expect(await users.givenUpAmong(other, [u.email])).to.deep.equal([]);
      expect(await users.givenUpAmong(org, [])).to.deep.equal([]);
    });

    it('an address stored with a blank character after it is the same address: its next holder is on hold', async () => {
      const org = await fx.newOrg();
      for (const blank of ['\u00a0', '\u3000'])
        for (const noted of [true, false]) {
          const address = email();
          const first = await person(org, address + blank);
          expect((await fx.read(org, first._id)).hold).to.equal(null);
          await users.markDeleted(org, first._id, noted ? undefined : { undoCreate: true }); // undoCreate: no note, as older releases
          expect(await usedAddresses.usedAmong(org, [address])).to.have.length(noted ? 1 : 0);
          expect(await users.givenUpAmong(org, [address])).to.deep.equal([address]);
          expect(await users.givenUpAmong(await fx.newOrg(), [address])).to.deep.equal([]);
          expect((await fx.read(org, (await person(org, address))._id)).hold).to.equal('full');
        }
    });

    it('two accounts of one batch with the same address, one stored with a blank character, are both on hold at an address used before', async () => {
      const org = await fx.newOrg();
      for (const noted of [true, false]) {
        const address = email();
        const first = await person(org, `${address}\u3000`);
        await users.markDeleted(org, first._id, noted ? undefined : { undoCreate: true }); // undoCreate: no note, as older releases
        const made = await users.createMany(org, [{ email: address }, { email: `${address}\u00a0` }, { email: email() }]);
        const holds = await Promise.all(made.map(async (m) => (await fx.read(org, m._id)).hold));
        expect(holds).to.deep.equal(['full', 'full', null]);
      }
    });

    it('first_join_of_an_account_created_disabled_needs_no_confirmation', async () => {
      const org = await fx.newOrg();
      const u = await person(org, email(), { isDisabled: true });
      expect((await fx.read(org, u._id)).hold).to.equal('unchecked');
      await users.settleHolds(org, [u._id]);
      expect((await fx.read(org, u._id)).hold).to.equal('unchecked');
      expect(await users.reinstate(org, u._id)).to.equal(false);
      await close(org, [u._id]);
      expect(await users.reinstate(await fx.newOrg(), u._id)).to.equal(false);
      expect(await users.reinstate(org, u._id)).to.equal(true);
      expect((await fx.read(org, u._id)).hold).to.equal(null);
    });

    it('an account created disabled at an address used before is held when it is switched on', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      await users.changeEmail(old._id, email('moved'));
      const u = await person(org, old.email, { isDisabled: true });
      await close(org, [u._id]);
      expect(await users.reinstate(org, u._id)).to.equal(true);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('a first switch-on at an address used before is held', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      const used = old.email;
      await users.changeEmail(old._id, email('moved'));
      const u = await person(org, used, { isDeleted: true });
      await close(org, [u._id]);
      await users.restoreByEmails(org, [used]);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('an address is the same one however it was typed', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      const used = old.email;
      await users.changeEmail(old._id, email('moved'));
      const u = await person(org, `  ${used.toUpperCase()} `);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('settleHolds looks up an account left unchecked, and only that', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await fx.leaveUnchecked(org, u._id);
      await users.settleHolds(await fx.newOrg(), [u._id]);
      expect((await fx.read(org, u._id)).hold).to.equal('unchecked');
      await users.settleHolds(org, [u._id]);
      expect((await fx.read(org, u._id)).hold).to.equal(null);
    });

    it('findHolders names who has an address: a person, switched off too, never removed, a service account or of another organisation', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const live = await person(org);
      const off = await person(org);
      await users.suspend(org, off._id);
      const removed = await person(org);
      await users.markDeleted(org, removed._id);
      const waiting = await person(org, email(), { isDisabled: true });
      const theirs = await person(other);
      const service = await users.create(org, { email: email('svc'), fullName: 'Bot', kind: 'service' });
      const asked = [live, off, removed, waiting, theirs, service].map((u) => u.email.toUpperCase());
      const found = (await users.findHolders(org, asked)).sort((a, b) => a.address.localeCompare(b.address));
      const expected = [
        { address: live.email, accountId: live._id, hold: null, life: null, switchedOff: false },
        { address: off.email, accountId: off._id, hold: 'full', life: (await fx.read(org, off._id)).life, switchedOff: true },
        { address: waiting.email, accountId: waiting._id, hold: 'unchecked', life: null, switchedOff: true },
      ].sort((a, b) => a.address.localeCompare(b.address));
      expect(found).to.deep.equal(expected);
      expect(await users.findHolders(org, [])).to.deep.equal([]);
    });

    it('liftHold lifts a full hold only for the org, account, address and life that were seen, once', async () => {
      const [org, other] = [await fx.newOrg(), await fx.newOrg()];
      const u = await person(org);
      await users.suspend(org, u._id);
      const life = (await fx.read(org, u._id)).life;
      // Suspended: a confirmation is for an account that is on.
      expect(await users.liftHold(org, u._id, u.email, life)).to.equal(false);
      await close(org, [u._id]);
      expect(await users.reinstate(org, u._id)).to.equal(true);
      const now = (await fx.read(org, u._id)).life;
      expect(await users.liftHold(other, u._id, u.email, now)).to.equal(false);
      expect(await users.liftHold(org, u._id, email(), now)).to.equal(false);
      expect(await users.liftHold(org, u._id, u.email, `${now}x`)).to.equal(false);
      expect(await users.liftHold(org, u._id, u.email, null)).to.equal(false);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
      const twice = await Promise.all([1, 2].map(() => users.liftHold(org, u._id, u.email.toUpperCase(), now)));
      expect(twice.sort()).to.deep.equal([false, true]);
      expect((await fx.read(org, u._id)).hold).to.equal(null);
      expect((await fx.read(org, u._id)).life).to.equal(now);
      await users.markDeleted(org, u._id);
      expect(await users.liftHold(org, u._id, u.email, (await fx.read(org, u._id)).life)).to.equal(false);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('liftHold leaves the hold while the graph is not closed for the life', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      await users.suspend(org, u._id);
      const { life } = await fx.read(org, u._id);
      // Off as well: on with a life that is not closed is what only MongoDB can hold (mongo-identity.itest.ts).
      expect(await users.liftHold(org, u._id, u.email, life)).to.equal(false);
      expect((await fx.read(org, u._id)).hold).to.equal('full');
    });

    it('what this release writes leaves nothing for the passes over an older release', async () => {
      const org = await fx.newOrg();
      await person(org);
      await users.markDeleted(org, (await person(org))._id);
      expect(await users.settleOlderWrites(org)).to.equal(0);
      expect(await users.backWithoutClose(org, null, 10)).to.deep.equal([]);
      expect(await users.noteClosedAfterReturn(org, [])).to.equal(0);
      expect((await users.holdChanged(org, ['f'.repeat(24)])).every((a) => a.state === 'gone')).to.equal(true);
    });

    it('an address stays its own account\'s until somebody gives it up', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const mine = new Map([[u.email, u._id]]);
      await usedAddresses.noteHolders(org, mine);
      await usedAddresses.noteErased(org);
      expect(await usedAddresses.usedAmong(org, [u.email], undefined, mine)).to.deep.equal([]);
      await users.markDeleted(org, u._id);
      expect(await usedAddresses.usedAmong(org, [u.email], undefined, mine)).to.deep.equal([u.email]);
      await usedAddresses.noteHolders(org, mine);
      expect(await usedAddresses.usedAmong(org, [u.email], undefined, mine)).to.deep.equal([u.email]);
    });

    it('a full hold with no life is lifted as such', async () => {
      const org = await fx.newOrg();
      const old = await person(org);
      await users.changeEmail(old._id, email('moved'));
      // A new account at a used address: full, and never removed itself.
      const next = await person(org, old.email);
      expect(await fx.read(org, next._id)).to.deep.include({ hold: 'full', life: null });
      // Only a full hold: one still to be looked up is not an administrator's to lift.
      await fx.leaveUnchecked(org, next._id);
      expect(await users.liftHold(org, next._id, next.email, null)).to.equal(false);
      await users.settleHolds(org, [next._id]);
      expect(await users.liftHold(org, next._id, next.email, null)).to.equal(true);
      expect((await fx.read(org, next._id)).hold).to.equal(null);
    });

    it('a confirmation that finds the hold still to be looked up lifts nothing, and the next one does', async () => {
      await withService(async () => {
        const org = await fx.newOrg();
        const old = await person(org);
        await users.changeEmail(old._id, email('moved'));
        const next = await person(org, old.email);
        const [hold] = await listHolds(org, [next.email]);
        await fx.leaveUnchecked(org, next._id);
        expect(await confirmHold(org, next.email, hold!.seen)).to.deep.equal({ accountId: null, lifted: false, checking: true });
        expect((await fx.read(org, next._id)).hold).to.equal('full');
        expect(await confirmHold(org, next.email, hold!.seen)).to.deep.equal({ accountId: next._id, lifted: true });
        expect((await fx.read(org, next._id)).hold).to.equal(null);
      });
    });

    for (const how of ['removed', 'suspended', 'never away'])
      it(`an account that was ${how}: a confirmation lifts its hold only with the graph closed for its last life`, () =>
        withService(async () => {
          const org = await fx.newOrg();
          const old = await person(org);
          await users.changeEmail(old._id, email('moved'));
          const u = await person(org, old.email);
          if (how === 'removed') await users.markDeleted(org, u._id);
          if (how === 'suspended') await users.suspend(org, u._id);
          if (how !== 'never away') {
            await fx.leaveUnchecked(org, u._id);
            expect(await listHolds(org, [u.email]), 'nobody can confirm an account that is off').to.deep.equal([]);
            await close(org, [u._id]);
            if (how === 'removed') await users.restoreByEmails(org, [u.email]);
            else expect(await users.reinstate(org, u._id)).to.equal(true);
          }
          const [hold] = await listHolds(org, [u.email]);
          await fx.leaveUnchecked(org, u._id);
          let calls = 0;
          let answer;
          do answer = await confirmHold(org, u.email, hold!.seen);
          while (!answer.lifted && ++calls < 3);
          expect(answer).to.deep.equal({ accountId: u._id, lifted: true });
          const { life, closedLife } = await fx.read(org, u._id);
          expect([closedLife, life === null]).to.deep.equal([life, how === 'never away']);
        }));

    it('a service account is never held, and nothing of it needs closing', async () => {
      const org = await fx.newOrg();
      const address = `svc-${email()}`.replace('@example.com', `-${org}@service.pipeshub.internal`);
      const svc = await person(org, address, { kind: 'service' });
      await users.markDeleted(org, svc._id);
      expect(await fx.read(org, svc._id)).to.deep.equal(EMPTY);
      expect(await users.prepareReturn(org, [svc._id])).to.deep.equal([]);
      expect(await usedAddresses.usedAmong(org, [address])).to.deep.equal([]);
    });

    it('two changes of address at once remember every address left behind', async () => {
      const org = await fx.newOrg();
      const u = await person(org);
      const targets = [email('a'), email('b'), email('c')];
      await Promise.all(targets.map((t) => users.changeEmail(u._id, t)));
      const now = (await users.getAny(org, u._id))!.email;
      const left = [u.email, ...targets].filter((a) => a !== now).sort();
      const used = (await usedAddresses.usedAmong(org, [u.email, ...targets])).filter((a) => a !== now).sort();
      expect(used).to.deep.equal(left);
    });
  });
}
