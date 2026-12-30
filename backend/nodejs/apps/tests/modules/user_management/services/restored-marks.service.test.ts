import 'reflect-metadata';
import { expect } from 'chai';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { getActivityRepository, setActivityRepository, type AccountChange } from '../../../../src/libs/repositories/activity';
import { setOrgRepository } from '../../../../src/libs/repositories/org';
import { setUsedAddressRepository } from '../../../../src/libs/repositories/used-address';
import { getUserRepository, setUserRepository } from '../../../../src/libs/repositories/user';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import {
  forgetMarksAfterRestore,
  OlderReleaseRepair,
} from '../../../../src/modules/user_management/services/restored-marks.service';
import { endFirstPass, requireChangesLooked, settleChanges, startFirstPass, takeAsked } from '../../../../src/modules/user_management/services/older-changes.service';

const KEY = configPaths.customSourcesRestored;
const nowhere = { connectorBackend: 'http://127.0.0.1:1', scopedJwtSecret: 'secret-of-the-pass-test-0123456789' };
const ORGS = ['a'.repeat(24), 'b'.repeat(24)];

describe('what the user service does after a restore and beside an older release', () => {
  let stored: Map<string, string>;
  let done: string[];
  let back: Record<string, Array<{ id: string; life: string }>>;
  let noted: string[];
  let failFor: string | undefined;
  let changes: Record<string, AccountChange[]>;
  let held: string[];
  let marks: Record<string, boolean>;
  let removed: string[];
  const kv = {
    get: async (key: string) => (stored.get(key) ?? null) as never,
    compareAndSet: async (key: string, expected: unknown, next: unknown) => {
      if ((stored.get(key) ?? null) !== expected) return false;
      stored.set(key, next as string);
      return true;
    },
  };
  const work = async (org: string) => {
    expect(getCurrentOrgId()).to.equal(org);
    if (org === failFor) throw new Error('no database');
    done.push(org);
    return 1;
  };

  beforeEach(() => {
    [stored, done, back, noted, failFor] = [new Map(), [], {}, [], undefined];
    setIdentityPort({ nextOrgId: async (after: string | null) => ORGS.find((o) => after === null || o > after) ?? null } as never);
    setOrgRepository({ forgetNoCustomSource: work, hadCustomSource: async (org: string) => marks[org] ?? null } as never);
    [changes, held, removed, marks] = [{}, [], [], { [ORGS[0]!]: true, [ORGS[1]!]: false }];
    setActivityRepository({
      nextOrgWithChanges: async (after: string | null) => ORGS.find((o) => (changes[o]?.length ?? 0) > 0 && (after === null || o > after)) ?? null,
      openChanges: async (org: string, after: string | null) => (changes[org] ?? []).filter((c) => after === null || c.id > after),
      deleteByIds: async (org: string, ids: string[]) => { removed.push(...ids); changes[org] = changes[org]!.filter((c) => !ids.includes(c.id)); return ids.length; },
      noteChangesSettled: async (org: string, ids: string[]) => { changes[org] = changes[org]!.filter((c) => !ids.includes(c.id)); },
    } as never);
    setUsedAddressRepository({ noteErased: async () => undefined } as never);
    setUserRepository({
      listFieldsByIds: async (ids: string[]) => ids.filter((id) => !id.startsWith('gone')).map((_id) => ({ _id, orgId: ORGS.find((o) => changes[o]?.some((c) => c.userId === _id)) })),
      holdChanged: async (org: string, ids: string[]) => {
        held.push(...ids);
        return ids.map((id) => ({ id, life: `life-${id}`, state: id.startsWith('off') ? 'off' : id.startsWith('gone') ? 'gone' : id.startsWith('busy') ? 'changing' : 'on' }));
      },
      settleOlderWrites: work,
      backWithoutClose: async (org: string, after: string | null) => (after === null ? (back[org] ?? []) : []),
      noteClosedAfterReturn: async (org: string, accounts: Array<{ id: string }>) => { noted.push(...accounts.map((a) => `${org}:${a.id}`)); return accounts.length; },
    } as never);
  });
  afterEach(() => {
    setIdentityPort(undefined as never);
    setOrgRepository(undefined as never);
    setUserRepository(undefined as never);
    endFirstPass();
    setActivityRepository();
    setUsedAddressRepository();
  });

  it('without a note it writes nothing', async () => {
    expect(await forgetMarksAfterRestore(kv)).to.equal(false);
    expect([done, stored.size]).to.deep.equal([[], 0]);
  });

  it('a note takes the marks of every organisation back, once for each run of the command', async () => {
    for (const id of ['r1', 'r2']) {
      stored.set(KEY, JSON.stringify({ id }));
      expect(await forgetMarksAfterRestore(kv)).to.equal(true);
      expect(await forgetMarksAfterRestore(kv)).to.equal(false);
    }
    expect(done).to.deep.equal([...ORGS, ...ORGS]);
  });

  it('a note whose work failed stops the start and is done by the next one', async () => {
    stored.set(KEY, JSON.stringify({ id: 'r1' }));
    failFor = ORGS[1];
    let error: unknown;
    await forgetMarksAfterRestore(kv).catch((e: unknown) => { error = e; });
    expect(error).to.be.instanceOf(Error);
    failFor = undefined;
    expect(await forgetMarksAfterRestore(kv)).to.equal(true);
  });

  it('a configuration store that does not answer stops the start', async () => {
    const down = { ...kv, get: async () => { throw new Error('down'); } };
    let error: unknown;
    await forgetMarksAfterRestore(down as never).catch((e: unknown) => { error = e; });
    expect(error).to.be.instanceOf(Error);
  });

  const MINUTE = 60_000;
  const T0 = 1_800_000_000_000;
  const never = async (): Promise<unknown> => undefined;
  const repairWith = (note: () => Promise<unknown> = never) => new OlderReleaseRepair(async () => nowhere, note);

  it('one organisation that fails keeps none of the others from it, and only it is tried again, after a growing wait', async () => {
    failFor = ORGS[0];
    const repair = repairWith();
    expect(await repair.accounts(T0)).to.equal(1);
    expect(done).to.deep.equal([ORGS[1]]);
    const tries: number[] = [];
    const users = { settleOlderWrites: async (org: string) => { expect(org).to.equal(ORGS[0]); tries.push(minute); throw new Error('no database'); } };
    setUserRepository(users as never);
    let minute = 1;
    for (; minute < 60; minute++) await repair.accounts(T0 + minute * MINUTE);
    expect(tries, 'after 1, 2, 4, 8, 16 and 32 minutes').to.deep.equal([1, 3, 7, 15, 31]);
  });

  it('every hour all organisations are looked at again, whatever went well before', async () => {
    const repair = repairWith();
    for (const minute of [0, 1, 59, 60, 61]) await repair.accounts(T0 + minute * MINUTE);
    expect(done).to.deep.equal([...ORGS, ...ORGS]);
  });

  it('a restore note that cannot be read keeps no hold from being written, and is tried again itself', async () => {
    let [reads, fails] = [0, true];
    const repair = repairWith(async () => { reads++; if (fails) throw new Error('no store'); });
    back = { [ORGS[1]!]: [{ id: 'u1', life: 'l1' }] };
    await repair.accounts(T0);
    expect(done).to.deep.equal(ORGS);
    // That organisation "never had a source", which may be wrong after a restore: the graph is asked, and does not answer.
    expect([reads, noted]).to.deep.equal([1, []]);
    fails = false;
    await repair.accounts(T0 + MINUTE);
    expect([reads, noted]).to.deep.equal([2, [`${ORGS[1]}:u1`]]);
    await repair.accounts(T0 + 2 * MINUTE);
    expect(reads).to.equal(2);
  });

  it('people an older release brought back: closed where a source may have been, only while the graph answers', async () => {
    back = Object.fromEntries(ORGS.map((o) => [o, [{ id: 'u1', life: 'l1' }]]));
    // the first organisation has a mark, and nobody answers for its graph; the second never had a source
    expect(await repairWith().accounts(T0)).to.equal(2);
    expect(noted).to.deep.equal([`${ORGS[1]}:u1`]);
  });

  const change = (id: string, userId: string | undefined, isBack = false, at = new Date()): AccountChange => ({ id, ...(userId ? { userId } : {}), back: isBack, at });

  const refused = (org: string): Promise<boolean> => requireChangesLooked(org).then(() => false, () => true);

  it('first pass: an organisation whose graph never answers keeps no other one waiting, and one that asked is looked at first', async () => {
    const [silent, asking] = ORGS as [string, string];
    changes = { [silent]: [change('1', 'on-1')], [asking]: [change('2', 'on-2')] };
    startFirstPass();
    expect([await refused(silent), await refused(asking)]).to.deep.equal([true, true]);
    takeAsked();
    await refused(asking);
    // While the pass is at the first organisation, the other one has had its look.
    let during: boolean[] = [];
    const users = getUserRepository();
    setUserRepository({ ...users, holdChanged: async (org: string, ids: string[]) => {
      during = [org === silent, await refused(asking), await refused(silent)];
      return users.holdChanged(org, ids);
    } } as never);
    const repair = repairWith();
    await repair.changes(T0);
    expect(during, 'at the silent one; the other is answered; the silent one still waits').to.deep.equal([true, false, true]);
    expect(changes[silent], 'still to be looked at').to.have.length(1);
    for (const minute of [1, 2, 3]) await repair.changes(T0 + minute * MINUTE);
    // It is answered as well: the account with the open change counts as on hold by itself.
    expect([await refused(silent), await refused(asking)]).to.deep.equal([false, false]);
  });

  it('first pass: one that could not read the changes has looked at nothing', async () => {
    changes = { [ORGS[0]!]: [change('1', 'on-1')] };
    startFirstPass();
    const activities = getActivityRepository();
    setActivityRepository({ ...activities, nextOrgWithChanges: async () => { throw new Error('no database'); } } as never);
    await repairWith().changes(T0).then(() => expect.fail('looked'), () => undefined);
    expect(await refused(ORGS[0]!)).to.equal(true);
    setActivityRepository(activities);
    await repairWith().changes(T0);
    expect(await refused(ORGS[0]!)).to.equal(false);
  });

  it('changes: an entry is done once its account is; the entry of a return waits an hour for the account to be on', async () => {
    const old = new Date(Date.now() - 2 * 60 * MINUTE);
    changes = { [ORGS[0]!]: [
      change('1', 'off-1'), change('2', 'off-2', true), change('3', 'off-3', true, old), change('4', 'gone-1', true), change('5', 'busy-1'),
      change('6', undefined), change('7', 'off-4', true), change('8', 'off-4'),
    ] };
    expect(await settleChanges(nowhere, ORGS[0]!)).to.equal(6);
    expect(changes[ORGS[0]!]!.map((c) => c.id)).to.deep.equal(['2', '5']);
  });

  it('changes: where no custom source ever was they are only marked, and no account is held', async () => {
    changes = { [ORGS[1]!]: [change('1', 'on-1'), change('2', 'off-1', true)] };
    expect(await settleChanges(nowhere, ORGS[1]!)).to.equal(2);
    expect([held, changes[ORGS[1]!]]).to.deep.equal([[], []]);
  });

  it('changes: not known whether there was a source counts as had one', async () => {
    marks = {};
    changes = { [ORGS[1]!]: [change('1', 'off-1')] };
    expect(await settleChanges(nowhere, ORGS[1]!)).to.equal(1);
    expect(held).to.deep.equal(['off-1']);
  });

  it('changes: an entry of an erased account goes, with or without a source; one of an account that is there stays, marked', async () => {
    for (const org of ORGS) {
      changes = { [org]: [change('1', 'gone-1'), change('2', 'off-1'), change('3', undefined)] };
      removed = [];
      expect(await settleChanges(nowhere, org)).to.equal(3);
      expect([removed, changes[org]]).to.deep.equal([['1'], []]);
    }
  });

  it('changes: one waiting organisation is tried every minute, each waits 5 minutes at most, and once the graph answers all are done', async () => {
    const orgs = Array.from('0123456789ab', (c) => c.repeat(24)); // more than the minutes of one wait, so that the one tried early does not hide the others
    marks = Object.fromEntries(orgs.map((o) => [o, true]));
    changes = Object.fromEntries(orgs.map((o) => [o, [change(`${o}1`, `off-${o}`)]]));
    const [activities, users] = [getActivityRepository(), getUserRepository()];
    setActivityRepository({ ...activities, nextOrgWithChanges: async (after: string | null) => orgs.find((o) => changes[o]!.length > 0 && (after === null || o > after)) ?? null } as never);
    let [down, minute] = [true, 0];
    const tries: Record<string, number[]> = {};
    setUserRepository({ ...users, listFieldsByIds: async (ids: string[]) => ids.map((_id) => ({ _id, orgId: _id.slice(4) })), holdChanged: async (org: string, ids: string[]) => {
      (tries[org] ??= []).push(minute);
      if (down) throw new Error('no graph');
      return users.holdChanged(org, ids);
    } } as never);
    const repair = repairWith();
    for (; minute < 40; minute++) await repair.changes(T0 + minute * MINUTE);
    for (const org of orgs) {
      const gaps = tries[org]!.slice(1).map((m, i) => m - tries[org]![i]!);
      expect(Math.max(...gaps), org).to.be.at.most(5);
    }
    for (let m = 1; m < 40; m++) expect(orgs.some((o) => tries[o]!.includes(m)), `minute ${String(m)}`).to.equal(true);
    down = false;
    expect(await repair.changes(T0 + minute * MINUTE), 'the first pass after the graph is back').to.equal(orgs.length);
  });
});
