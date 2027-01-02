/**
 * What becomes of a person's dashboards when their account is removed, restored or erased: the steps of user management with the
 * real user and dashboard repositories of the store under test.
 */
import { expect } from 'chai';
import { setActivityRepository } from '../../../src/libs/repositories/activity';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { getDashboardRepository, setDashboardRepository, STEP_SIZE, type DashboardDto } from '../../../src/libs/repositories/dashboard';
import { getItemPinRepository, setItemPinRepository, type PinnedItem } from '../../../src/libs/repositories/item-pin';
import { setOAuthTokenRepository } from '../../../src/libs/repositories/oauth-token';
import { setPictureRepository } from '../../../src/libs/repositories/picture';
import { setProjectRepository } from '../../../src/libs/repositories/project';
import { setResetLinkRepository } from '../../../src/libs/repositories/reset-link';
import { setSemanticSearchRepository } from '../../../src/libs/repositories/semantic-search';
import { setSessionFamilyRepository } from '../../../src/libs/repositories/session-family';
import { setSlackUserLinkRepository } from '../../../src/libs/repositories/slack-user-link';
import { getUserRepository, setUserRepository, type UserDto } from '../../../src/libs/repositories/user';
import { resolveDataRetention } from '../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../src/libs/services/janitor';
import { createUserPurgeTask, eraseUserDocs, purgeResultKey } from '../../../src/modules/user_management/janitor/user-purge.task';
import { deactivateUser, giveBackDashboards, handOverDashboards } from '../../../src/modules/user_management/services/user-lifecycle.service';
import { outsideUnit } from '../../../src/libs/db/uow';
import { definition } from './dashboard.contract';

/** Beside the unit of work that is open where it is called, not in it. */
const outside = outsideUnit;

export interface LeavingFixture {
  /** Whether the store has transactions; false on a standalone MongoDB. */
  rsAvailable: boolean;
  newOrg(): Promise<string>;
  /** A live account; its id. */
  account(orgId: string, role: 'admin' | 'member'): Promise<string>;
  setRole(orgId: string, userId: string, role: 'admin' | 'member'): Promise<void>;
  /** Changes the account in the store alone. */
  become(orgId: string, userId: string, state: 'disabled' | 'a service account'): Promise<void>;
  /** Runs `fn` as a request of the organisation. */
  as<T>(orgId: string, fn: () => Promise<T>): Promise<T>;
  /** Every stored dashboard of the organisation, read past the repository. */
  stored(orgId: string): Promise<unknown[]>;
}

/** What the steps reach, picked again for the store under test: another suite of the same run may have used the other one. */
const pickAgain = (): void => {
  for (const reset of [
    setActivityRepository, setConversationRepository, setDashboardRepository, setItemPinRepository, setOAuthTokenRepository, setPictureRepository, setProjectRepository,
    setResetLinkRepository, setSemanticSearchRepository, setSessionFamilyRepository, setSlackUserLinkRepository, setUserRepository,
  ])
    reset();
};

export function describeDashboardLeaving(fx: () => LeavingFixture): void {
  describe('the dashboards of a person who leaves', () => {
    let orgId: string;
    let admin: string;
    let ada: string;
    let bob: string;

    const as = <T>(fn: () => Promise<T>): Promise<T> => fx().as(orgId, fn);
    const make = (owner: string, title: string, ...readers: string[]): Promise<DashboardDto> =>
      as(async () => {
        const repo = getDashboardRepository();
        const person = { orgId, userId: owner };
        const made = await repo.create({ owner: person, definition: definition(title) });
        if (typeof made === 'string') throw new Error(made);
        if (readers.length === 0) return made;
        const shared = await repo.setShares(person, made._id, made, { add: readers.map((id) => ({ type: 'user' as const, id })) });
        if (shared === null || typeof shared === 'string') throw new Error('not shared');
        return shared;
      });
    const titles = async (userId: string): Promise<string[]> =>
      (await as(() => getDashboardRepository().list({ orgId, userId }, { skip: 0, limit: 100 }))).rows.map((r) => r.title).sort();
    /** The account as the delete leaves it: removed, with the admin who takes over what it owned. */
    const removeAccount = async (userId: string, extra: { deleteData?: boolean; heirUserId?: string | null } = {}): Promise<UserDto> => {
      const removed = await as(() => getUserRepository().markDeleted(orgId, userId, { heirUserId: admin, handedOverProjects: [], deletedBy: admin, ...extra }));
      if (!removed) throw new Error('not removed');
      return removed;
    };
    const handOver = (removed: UserDto): Promise<number> => as(() => handOverDashboards(removed, fx().rsAvailable));
    const restore = async (removed: UserDto): Promise<UserDto> => {
      const users = getUserRepository();
      // the step before every way back: without it nobody is restored
      expect(await as(async () => users.noteClosed(orgId, await users.prepareReturn(orgId, [removed._id])))).to.equal(true);
      const [back] = await as(() => users.restoreByEmails(orgId, [removed.email]));
      if (!back?.purge?.restoredAt) throw new Error('no open restore');
      return back;
    };
    const giveBack = (back: UserDto): Promise<boolean> => as(() => giveBackDashboards(orgId, back._id, back.purge));
    const erase = (removed: UserDto, purge: UserDto['purge']): Promise<void> => as(() => eraseUserDocs({ ...removed, purge }, new Date(removed.deletedAt ?? 0)));
    const said = (run: Promise<unknown>): Promise<string> => run.then(() => 'done', (e: Error) => e.constructor.name);

    before(pickAgain);
    after(pickAgain);

    beforeEach(async () => {
      orgId = await fx().newOrg();
      [admin, ada, bob] = [await fx().account(orgId, 'admin'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
    });

    it('go to the admin who takes over at once, shared or not, and a second delete moves nothing more', async () => {
      await make(ada, 'Private');
      const shared = await make(ada, 'Shared', bob);
      const removed = await removeAccount(ada);
      expect(await handOver(removed)).to.equal(2);
      expect([await titles(ada), await titles(admin)]).to.deep.equal([[], ['Private', 'Shared']]);
      const found = await as(() => getDashboardRepository().findOpenable({ orgId, userId: admin }, shared._id));
      const now = found?.relation === 'owner' ? found.dashboard : undefined;
      expect(now?.shares.map((s) => s.principal.id)).to.deep.equal([bob]);
      const before = await fx().stored(orgId);
      expect(await handOver(removed)).to.equal(0);
      expect(await fx().stored(orgId)).to.deep.equal(before);
    });

    it('stay with the person until the erase when their data is to be deleted, but for those somebody else reads', async () => {
      await make(ada, 'Private');
      await make(ada, 'Shared', bob);
      const removed = await removeAccount(ada, { deleteData: true });
      expect(await handOver(removed)).to.equal(1);
      expect([await titles(ada), await titles(admin)]).to.deep.equal([['Private'], ['Shared']]);
      await erase(removed, { heirUserId: admin, deleteData: true, requestedAt: 1 });
      expect(await titles(admin)).to.deep.equal(['Shared']);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada).and.not.contain('Private');
    });

    it('are not handed to somebody who is no admin any more, nor taken from an account that was restored meanwhile', async () => {
      await make(ada, 'Mine');
      const removed = await removeAccount(ada);
      await fx().setRole(orgId, admin, 'member');
      expect(await said(handOver(removed))).to.equal('Error');
      expect(await titles(ada)).to.deep.equal(['Mine']);
      await fx().setRole(orgId, admin, 'admin');
      await restore(removed);
      expect(await said(handOver(removed))).to.equal('RemovedNoLongerError');
      expect([await titles(ada), await titles(admin)]).to.deep.equal([['Mine'], []]);
    });

    it('wait for the erase when nobody can take them', async () => {
      await make(ada, 'Mine');
      expect(await handOver(await removeAccount(ada, { heirUserId: null }))).to.equal(0);
      expect(await titles(ada)).to.deep.equal(['Mine']);
    });

    it('come back with the account, whoever has them by now, and only while that restore is open', async () => {
      await make(ada, 'First');
      await make(ada, 'Second', admin);
      const removed = await removeAccount(ada);
      await handOver(removed);
      const back = await restore(removed);
      const restoredAt = back.purge?.restoredAt ?? 0;
      expect(await giveBack({ ...back, purge: { ...back.purge, restoredAt: restoredAt - 1 } }), 'another restore').to.equal(false);
      expect(await giveBack({ ...back, purge: undefined }), 'no restore').to.equal(false);
      expect(await titles(ada)).to.deep.equal([]);
      // the first admin leaves as well, and a third person has them now
      await as(() => getDashboardRepository().handOver(orgId, admin, bob, 'all'));
      expect(await giveBack(back)).to.equal(true);
      expect([await titles(ada), await titles(admin), await titles(bob)]).to.deep.equal([['First', 'Second'], [], []]);
      const before = await fx().stored(orgId);
      expect(await giveBack(back), 'again').to.equal(true);
      expect(await fx().stored(orgId)).to.deep.equal(before);
    });

    it('hold their id nowhere once the account is erased, also those a hand-over missed and those of others', async () => {
      await make(ada, 'Handed over', bob);
      const removed = await removeAccount(ada);
      await handOver(removed);
      await make(ada, 'Missed');
      await make(bob, 'Of Bob', ada);
      expect(JSON.stringify(await fx().stored(orgId))).to.contain(ada);
      const purge = { heirUserId: admin, requestedAt: 1 };
      await erase(removed, purge);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada);
      expect([await titles(admin), await titles(bob)]).to.deep.equal([['Handed over', 'Missed'], ['Of Bob']]);
      const before = await fx().stored(orgId);
      await erase(removed, purge);
      expect(await fx().stored(orgId)).to.deep.equal(before);
    });

    it("take no pin along: the person's own wait for a restore and go with the erase, those of others stay", async () => {
      const made = await make(ada, 'Pinned');
      const [hers, file]: PinnedItem[] = [{ kind: 'dashboard', id: made._id }, { kind: 'artifact', id: 'a-file' }];
      const pinsOf = (userId: string): Promise<PinnedItem[]> =>
        as(async () => (await getItemPinRepository().list({ orgId, userId })).map(({ kind, id }) => ({ kind, id })));
      for (const [userId, item] of [[ada, hers!], [bob, file!]] as const) await as(() => getItemPinRepository().pin({ orgId, userId }, item, { hidden: [], unread: [] }));
      const removed = await removeAccount(ada);
      await handOver(removed);
      expect([await pinsOf(ada), await pinsOf(admin)]).to.deep.equal([[hers], []]);
      await erase(removed, { heirUserId: admin, requestedAt: 1 });
      expect([await pinsOf(ada), await pinsOf(bob), await titles(admin)]).to.deep.equal([[], [file], ['Pinned']]);
    });

    it('do not go on for a reader who has left: with the data to be deleted, they are deleted with the private ones', async () => {
      const left = await fx().account(orgId, 'member');
      await make(ada, 'read by somebody who has left', left);
      await make(ada, 'read by Bob too', left, bob);
      await removeAccount(left);
      const removed = await removeAccount(ada, { deleteData: true });
      expect(await handOver(removed)).to.equal(1);
      expect([await titles(ada), await titles(admin)]).to.deep.equal([['read by somebody who has left'], ['read by Bob too']]);
      await erase(removed, { heirUserId: admin, deleteData: true, requestedAt: 1 });
      expect(await titles(admin)).to.deep.equal(['read by Bob too']);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada);
    });

    it('a purge gives what is left to somebody who is an admin then, not to the one its request named', async () => {
      const heir = await fx().account(orgId, 'member');
      await make(ada, 'Left behind');
      const removed = await removeAccount(ada, { heirUserId: null });
      await erase(await removeAccount(heir), { heirUserId: admin, requestedAt: 1 });
      await erase(removed, { heirUserId: heir, requestedAt: 1 });
      expect(await titles(admin)).to.deep.equal(['Left behind']);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(heir).and.not.contain(ada);
    });

    it('a purge that finds no admin at all stops, and deletes nothing', async () => {
      await make(ada, 'Mine');
      const removed = await removeAccount(ada, { heirUserId: null });
      await fx().setRole(orgId, admin, 'member');
      expect(await said(erase(removed, { heirUserId: admin, requestedAt: 1 }))).to.equal('Error');
      expect(await titles(ada)).to.deep.equal(['Mine']);
      await fx().setRole(orgId, admin, 'admin');
      await erase(removed, { heirUserId: admin, requestedAt: 1 });
      expect(await titles(admin)).to.deep.equal(['Mine']);
    });

    it('a purge that ends after any of its calls is finished by the next', async () => {
      for (let at = 1; at <= 4; at += 1) {
        const [person, other] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
        await make(person, `hers ${String(at)}`, other);
        await make(other, 'his', person);
        const removed = await removeAccount(person);
        const real = getDashboardRepository();
        let calls = 0;
        const ending = new Proxy(real, {
          get: (target, name) => {
            const method = Reflect.get(target, name) as unknown;
            if (typeof method !== 'function') return method;
            return async (...args: unknown[]) => {
              if ((calls += 1) > at) throw new Error('the process has ended');
              return (method as (...a: unknown[]) => unknown).apply(target, args);
            };
          },
        });
        const purge = { heirUserId: admin, requestedAt: 1 };
        setDashboardRepository(ending);
        try {
          await said(erase(removed, purge));
        } finally {
          setDashboardRepository(real);
        }
        await erase(removed, purge);
        expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(person);
        expect(await titles(admin)).to.include(`hers ${String(at)}`);
        expect(await titles(other)).to.deep.equal(['his']);
      }
    });

    it('more than one step can take: a removal and a restore that stop after a step are finished by the next, and a purge deletes none of them', async () => {
      const many = 2 * STEP_SIZE + 3;
      for (let n = 0; n < many; n += 1) await make(ada, `d${String(n)}`);
      const count = async (userId: string): Promise<number> => (await as(() => getDashboardRepository().list({ orgId, userId }, { skip: 0, limit: 1 }))).total;
      const real = getDashboardRepository();
      const stopsAfterOne = async (run: () => Promise<unknown>): Promise<void> => {
        let calls = 0;
        setDashboardRepository(
          new Proxy(real, {
            get: (target, name) => {
              const method = Reflect.get(target, name) as unknown;
              if (typeof method !== 'function') return method;
              return async (...args: unknown[]) => {
                if ((name === 'handOver' || name === 'giveBack') && (calls += 1) > 1) throw new Error('the process has ended');
                return (method as (...a: unknown[]) => unknown).apply(target, args);
              };
            },
          }),
        );
        try {
          expect(await said(run())).to.equal('Error');
        } finally {
          setDashboardRepository(real);
        }
      };
      const removed = await removeAccount(ada);
      await stopsAfterOne(() => handOver(removed));
      expect([await count(ada), await count(admin)]).to.deep.equal([many - STEP_SIZE, STEP_SIZE]);
      expect(await handOver(removed)).to.equal(many - STEP_SIZE);
      const back = await restore(removed);
      await stopsAfterOne(() => giveBack(back));
      expect([await count(ada), await count(admin)]).to.deep.equal([STEP_SIZE, many - STEP_SIZE]);
      expect(await giveBack(back)).to.equal(true);
      expect([await count(ada), await count(admin)]).to.deep.equal([many, 0]);
      const purge = { heirUserId: admin, requestedAt: 1 };
      const again = await removeAccount(ada);
      await stopsAfterOne(() => erase(again, purge));
      expect(await count(admin)).to.equal(STEP_SIZE);
      await erase(again, purge);
      expect([await count(ada), await count(admin)]).to.deep.equal([0, many]);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada);
    });

    for (const deleteData of [false, true])
      it(`a restore of an earlier removal that comes late brings nothing back, wherever the purge stands${deleteData ? '; private ones go with their owner' : ''}`, async () => {
        // The last write of such a restore, as a server without transactions lets it through: before the first call of the purge, the second, …
        for (let at = 1; ; at += 1) {
          const person = await fx().account(orgId, 'member');
          const names = ['Shared', 'Also shared', ...(deleteData ? [] : ['Private'])].map((n) => `${n} ${String(at)}`);
          await make(person, names[0]!, bob);
          await make(person, names[1]!, bob);
          await make(person, `Private ${String(at)}`);
          const removed = await removeAccount(person, { deleteData });
          await handOver(removed);
          const real = getDashboardRepository();
          let calls = 0;
          let came = false;
          setDashboardRepository(
            new Proxy(real, {
              get: (target, name) => {
                const method = Reflect.get(target, name) as unknown;
                if (typeof method !== 'function') return method;
                return async (...args: unknown[]) => {
                  if ((calls += 1) === at) {
                    came = true;
                    await outside(() => as(() => target.giveBack(orgId, person)));
                  }
                  return (method as (...a: unknown[]) => unknown).apply(target, args);
                };
              },
            }),
          );
          try {
            await erase(removed, { heirUserId: admin, deleteData, requestedAt: 1 });
          } finally {
            setDashboardRepository(real);
          }
          expect(await as(() => real.giveBack(orgId, person)), 'and after it').to.equal(0);
          expect((await titles(admin)).filter((t) => t.endsWith(` ${String(at)}`)), `before call ${String(at)}`).to.deep.equal(names.sort());
          expect(JSON.stringify(await fx().stored(orgId)), `before call ${String(at)}`).to.not.contain(person);
          if (!came) break;
          expect(at, 'the purge ends').to.be.lessThan(40);
        }
      }).timeout(180_000);

    it('an heir who is an admin no longer gets no further step, and the next run gives the rest to somebody who is one', async () => {
      const many = 2 * STEP_SIZE + 3;
      const count = async (userId: string): Promise<number> => (await as(() => getDashboardRepository().list({ orgId, userId }, { skip: 0, limit: 1 }))).total;
      /** Takes the role from `heir` as soon as the first step is done, before anything of the second. */
      const demotedAfterOne = async (heir: string, run: () => Promise<unknown>): Promise<string> => {
        const [dashboards, users] = [getDashboardRepository(), getUserRepository()];
        let steps = 0;
        let demoted = false;
        const demote = async (): Promise<void> => {
          if (steps === 0 || demoted) return;
          demoted = true;
          await fx().setRole(orgId, heir, 'member');
        };
        const watched = <T extends object>(of: T, name: string, after: () => void): T =>
          new Proxy(of, {
            get: (target, key) => {
              const method = Reflect.get(target, key) as unknown;
              if (typeof method !== 'function') return method;
              return async (...args: unknown[]) => {
                if (key !== name) return (method as (...a: unknown[]) => unknown).apply(target, args);
                await demote();
                const answer: unknown = await (method as (...a: unknown[]) => unknown).apply(target, args);
                after();
                return answer;
              };
            },
          });
        setDashboardRepository(watched(dashboards, 'handOver', () => (steps += 1)));
        setUserRepository(watched(users, 'holdLiveAdmin', () => undefined));
        try {
          return await said(run());
        } finally {
          setDashboardRepository(dashboards);
          setUserRepository(users);
        }
      };
      for (const how of ['the purge', 'a removal', 'a removal by the shared steps'] as const) {
        const [person, heir] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
        await fx().setRole(orgId, heir, 'admin');
        const had = await count(admin);
        for (let n = 0; n < many; n += 1) await make(person, `d${String(n)}`);
        const purge = { heirUserId: heir, requestedAt: 1 };
        let removed: UserDto | undefined;
        if (how !== 'a removal by the shared steps') removed = await removeAccount(person, { heirUserId: heir });
        const outcome = await demotedAfterOne(heir, () => {
          if (how === 'the purge') return erase(removed!, purge);
          if (how === 'a removal') return handOver(removed!);
          return as(() => deactivateUser(orgId, person, { actorUserId: heir, reason: 'delete' }));
        });
        expect([outcome, await count(heir), await count(person)], how).to.deep.equal(['Error', STEP_SIZE, many - STEP_SIZE]);
        await erase(removed ?? (await removeAccount(person)), { heirUserId: heir, requestedAt: 1 });
        expect([await count(heir), await count(admin) - had, await count(person)], how).to.deep.equal([STEP_SIZE, many - STEP_SIZE, 0]);
      }
    });

    describe('two things at once', () => {
      const ROUNDS = 3;
      const answer = (run: Promise<unknown>): Promise<string> => run.then(String, (e: Error) => e.constructor.name);

      it('two deletes that chose different admins: each dashboard has one owner, and a restore finds them all', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [person, second] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
          await fx().setRole(orgId, second, 'admin');
          for (let n = 0; n < 4; n += 1) await make(person, `d${String(n)}`);
          const removed = await removeAccount(person);
          const did = await Promise.all([answer(handOver(removed)), answer(handOver({ ...removed, purge: { ...removed.purge, heirUserId: second } }))]);
          expect([(await titles(admin)).length + (await titles(second)).length, await titles(person)], did.join()).to.deep.equal([4, []]);
          expect(await giveBack(await restore(removed))).to.equal(true);
          expect([(await titles(person)).length, await titles(admin), await titles(second)]).to.deep.equal([4, [], []]);
        }
      });

      it('a restore while the heir is removed: the person has them, whoever comes first', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [person, heir] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
          await fx().setRole(orgId, heir, 'admin');
          await make(person, 'one');
          const removed = await removeAccount(person, { heirUserId: heir });
          expect(await handOver(removed)).to.equal(1);
          await fx().setRole(orgId, heir, 'member');
          const gone = await removeAccount(heir);
          const back = await restore(removed);
          const did = await Promise.all([answer(giveBack(back)), answer(handOver(gone))]);
          // the next invite runs a give-back that failed again
          if (did[0] !== 'true') await giveBack(back);
          await erase(gone, { heirUserId: admin, requestedAt: 1 });
          expect([await titles(person), await titles(admin)], did.join()).to.deep.equal([['one'], []]);
          expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(heir);
        }
      });

      it('a restore beside the hand-over of its own delete ends with the person', async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const person = await fx().account(orgId, 'member');
          for (let n = 0; n < 3; n += 1) await make(person, `d${String(n)}`);
          const removed = await removeAccount(person);
          const [, back] = await Promise.all([answer(handOver(removed)), restore(removed)]);
          await giveBack(back);
          expect([(await titles(person)).length, await titles(admin)]).to.deep.equal([3, []]);
        }
      });
    });

    it('those of another organisation stay as they are, though the person has the same id there', async () => {
      const elsewhere = await fx().newOrg();
      await fx().as(elsewhere, () => getDashboardRepository().create({ owner: { orgId: elsewhere, userId: ada }, definition: definition('elsewhere') }));
      const before = await fx().stored(elsewhere);
      await make(ada, 'here');
      const removed = await removeAccount(ada);
      await handOver(removed);
      await erase(removed, { heirUserId: admin, requestedAt: 1 });
      expect(await fx().stored(elsewhere)).to.deep.equal(before);
    });

    it('the whole purge task, from its request to the end: the account is gone, and no dashboard names it', async () => {
      await make(ada, 'Left behind', bob);
      await make(bob, 'Of Bob', ada);
      await removeAccount(ada, { heirUserId: null });
      const answers = new Map<string, unknown>();
      const events: Array<{ eventType: string; payload: { requestedAt?: number } }> = [];
      const task = createUserPurgeTask(
        { get: async <T>(key: string) => (answers.get(key) ?? null) as T | null, delete: async (key: string) => void answers.delete(key) },
        { orgs: async () => [orgId], appendEvent: async (event) => void events.push(event as never) },
      );
      const run = () =>
        task.runBatch({
          settings: resolveDataRetention({}, {}),
          task: { enabled: true, dryRun: false },
          cursor: {},
          attempts: new AttemptLedger({}, Date.now()),
          now: new Date(Date.now() + 400 * 24 * 3_600_000),
          logger: { info() {}, warn() {}, error() {}, debug() {} } as never,
        });
      const first = await run();
      expect([first.processed, first.failed, events.length], 'the connectors service is asked first').to.deep.equal([1, 0, 1]);
      expect(await titles(ada)).to.deep.equal(['Left behind']);
      answers.set(purgeResultKey(orgId, ada), JSON.stringify({ state: 'done', counts: {}, requestedAt: events[0]!.payload.requestedAt }));
      const second = await run();
      expect([second.deleted, second.failed]).to.deep.equal([1, 0]);
      expect(await as(() => getUserRepository().getAny(orgId, ada))).to.equal(null);
      expect([await titles(admin), await titles(bob)]).to.deep.equal([['Left behind'], ['Of Bob']]);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(ada);
    });

    it('an account without any leaves, comes back and is erased without a change to those of others', async () => {
      await make(bob, 'Of Bob', admin);
      const before = await fx().stored(orgId);
      const removed = await removeAccount(ada);
      expect(await handOver(removed)).to.equal(0);
      const back = await restore(removed);
      expect(await giveBack(back)).to.equal(true);
      await erase(await removeAccount(ada), { heirUserId: admin, requestedAt: 1 });
      expect(await fx().stored(orgId)).to.deep.equal(before);
    });
  });
}
