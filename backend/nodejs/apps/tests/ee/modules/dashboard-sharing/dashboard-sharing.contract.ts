// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

/**
 * What sharing a dashboard gives, on the store under test: who may open it, what its owner is asked before readers get other
 * words, how an administrator stops it, and that nobody who has left is written back. `DASHBOARD_ROUNDS` sets how often the
 * races are run.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardSharing } from '../../../../src/libs/edition/dashboard-sharing';
import {
  getDashboardRepository,
  setDashboardRepository,
  type DashboardDto,
  type DashboardPerson,
  type DashboardRepository,
  type DashboardViewer,
  type OpenDashboard,
  type Unconfirmed,
} from '../../../../src/libs/repositories/dashboard';
import * as docStore from '../../../../src/libs/repositories/doc-store';
import { getUserRepository, setUserRepository } from '../../../../src/libs/repositories/user';
import { makeCopy } from '../../../../src/modules/dashboards/services/copying';
import { shareWith } from '../../../../src/ee/modules/dashboard-sharing/services/sharing';
import { eraseUserDocs } from '../../../../src/modules/user_management/janitor/user-purge.task';
import { definition, tile, type DashboardFixture } from '../../../stores/contract/dashboard.contract';
import type { LeavingFixture } from '../../../stores/contract/dashboard-leaving.contract';

const ROUNDS = Number(process.env.DASHBOARD_ROUNDS ?? 100);

const dashboardOf = (answer: DashboardDto | Unconfirmed | string | null): DashboardDto => {
  if (answer === null || typeof answer === 'string' || 'unconfirmed' in answer) throw new Error(`no dashboard, but ${JSON.stringify(answer)}`);
  return answer;
};
const user = (p: { userId: string }): { type: 'user'; id: string } => ({ type: 'user', id: p.userId });
const wait = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

export function describeDashboardSharing(fx: () => DashboardFixture): void {
  describe('a shared dashboard', () => {
    let repo: DashboardRepository;
    let orgId: string;
    let ada: DashboardPerson;
    let bob: DashboardPerson;
    let eve: DashboardPerson;

    const someone = (): DashboardPerson => ({ orgId, userId: fx().newId() });
    /** As a request looks somebody up: they stand for themselves. */
    const as = (p: DashboardPerson): DashboardViewer => ({ ...p, principals: [user(p)] });
    const make = async (owner = ada, title = 'My tickets'): Promise<DashboardDto> => dashboardOf(await repo.create({ owner, definition: definition(title) }));
    const share = async (d: DashboardDto, owner: DashboardPerson, ...readers: DashboardPerson[]): Promise<DashboardDto> =>
      dashboardOf(await repo.setShares(owner, d._id, d, { add: readers.map(user) }));
    const opened = (p: DashboardPerson, id: string): Promise<OpenDashboard | null> => repo.findOpenable(as(p), id);
    const titleFor = async (p: DashboardPerson, id: string): Promise<string | null> => (await opened(p, id))?.dashboard.definition?.data.title ?? null;
    const list = (p: DashboardPerson, query: { skip?: number; limit?: number; search?: string } = {}) => repo.list(as(p), { skip: 0, limit: 50, ...query });

    beforeEach(() => {
      repo = fx().repo;
      orgId = fx().newId();
      [ada, bob, eve] = [someone(), someone(), someone()];
    });

    describe('who may open it', () => {
      it('its owner and whoever it is shared with now; a reader is not told who else reads it or who saved it', async () => {
        const d = await share(await make(), ada, bob, eve);
        expect(await opened(ada, d._id)).to.deep.equal({ relation: 'owner', dashboard: d });
        const theirs = await opened(bob, d._id);
        expect(theirs?.relation).to.equal('reader');
        expect(Object.keys(theirs?.dashboard ?? {}).sort()).to.deep.equal(['_id', 'definition', 'orgId', 'ownedSince', 'ownerUserId', 'savedAt', 'version']);
        expect(JSON.stringify(theirs)).to.not.contain(eve.userId).and.not.contain(bob.userId);
        const less = dashboardOf(await repo.setShares(ada, d._id, d, { remove: [user(bob)] }));
        expect(await opened(bob, d._id), 'no longer shared').to.equal(null);
        await share(less, ada, bob);
        expect((await opened(bob, d._id))?.relation).to.equal('reader');
      });

      it('not shared, missing, no id, and the same people in another organisation get one answer', async () => {
        const d = await share(await make(), ada, bob);
        const elsewhere = { orgId: fx().newId(), userId: bob.userId };
        const answers = [
          await opened(eve, d._id),
          await opened(bob, fx().newId()),
          await opened(bob, 'nope'),
          await opened(elsewhere, d._id),
          await repo.findOpenable({ ...eve, principals: [] }, d._id),
          await repo.findOpenable({ ...eve, principals: [{ type: 'user', id: 'nobody' }] }, d._id),
        ];
        expect(answers).to.deep.equal(answers.map(() => null));
        expect((await list(eve)).total + (await list(elsewhere)).total).to.equal(0);
      });

      it('of many ids, gives the summaries of exactly those that would open, and holds exactly those', async () => {
        const [mine, his, gone, hers] = [await make(ada, 'Mine'), await share(await make(bob, 'His'), bob, ada), await share(await make(bob, 'Gone'), bob, ada), await make(eve, 'Hers')];
        await repo.setShares(bob, gone._id, gone, { remove: [user(ada)] });
        const all = [mine._id, his._id, gone._id, hers._id, fx().newId(), 'nope'];
        const alike = { ...eve, principals: [{ type: 'circle', id: ada.userId }] } as unknown as DashboardViewer;
        for (const viewer of [as(ada), as(bob), as(eve), ada, alike, { ...as(ada), orgId: fx().newId() }]) {
          const opens = await Promise.all(all.map((id) => repo.findOpenable(viewer, id)));
          const found = await repo.findOpenableSummaries(viewer, all);
          expect(found.map((d) => [d._id, d.ownerUserId]).sort()).to.deep.equal(opens.flatMap((o) => (o ? [[o.dashboard._id, o.dashboard.ownerUserId]] : [])).sort());
          expect(await Promise.all(all.map((id) => repo.holdOpenable(viewer, id)))).to.deep.equal(opens.map((o) => o?.dashboard.version ?? null));
        }
        expect((await opened(bob, his._id))?.dashboard, 'holding it changes nothing').to.deep.include({ version: 1, shareRevision: 1 });
      });

      it('somebody who stands for another kind of thing with the same id opens nothing', async () => {
        const d = await share(await make(), ada, bob);
        const alike = { ...eve, principals: [{ type: 'circle', id: bob.userId }] } as unknown as DashboardViewer;
        expect(await repo.findOpenable(alike, d._id)).to.equal(null);
        expect(await repo.list(alike, { skip: 0, limit: 10 })).to.deep.equal({ rows: [], total: 0 });
      });

      it('a reader can change nothing of it', async () => {
        const d = await share(await make(), ada, bob);
        const got = [
          await repo.saveVersion(as(bob), d._id, d, definition('x'), true),
          await repo.setShares(as(bob), d._id, d, { remove: [user(bob)] }),
          await repo.findVersion(as(bob), d._id, 1),
          (await repo.history(as(bob), d._id)).length,
          await repo.remove(as(bob), d._id),
        ];
        expect(got).to.deep.equal([null, null, null, 0, false]);
        expect((await opened(ada, d._id))?.dashboard).to.deep.equal(d);
      });

      it('lists what is shared among the own ones, last saved first, once each, in pages and by the words of a title', async () => {
        const shared = await make(ada, 'Shared by Ada');
        await wait(5);
        const own = await make(bob, 'Of Bob');
        await wait(5);
        await make(ada, 'Private of Ada');
        await share(shared, ada, bob);
        const { rows, total } = await list(bob);
        expect([rows.map((r) => [r.title, r.ownerUserId]), total]).to.deep.equal([[['Of Bob', bob.userId], ['Shared by Ada', ada.userId]], 2]);
        expect((await list(bob, { skip: 1, limit: 1 })).rows.map((r) => r._id)).to.deep.equal([shared._id]);
        expect((await list(bob, { search: 'SHARED' })).rows.map((r) => r._id)).to.deep.equal([shared._id]);
        expect((await list(bob, { search: 'Private' })).total).to.equal(0);
        expect((await repo.list(bob, { skip: 0, limit: 10 })).rows.map((r) => r._id), 'without what stands for them, their own').to.deep.equal([own._id]);
        // a reader who takes it over has it once
        await repo.handOver(orgId, ada.userId, bob.userId, 'all');
        expect((await list(bob)).total).to.equal(3);
        const heir = await opened(bob, shared._id);
        expect([heir?.relation, heir?.dashboard.ownedSince instanceof Date]).to.deep.equal(['owner', true]);
      });
    });

    describe('what its owner is asked', () => {
      const changed = (d: DashboardDto, change: object): object => ({ ...d.definition?.data, ...change });

      it('a change that readers see is not written without a yes, and says what it changes and for how many', async () => {
        const d = await share(await make(), ada, bob, eve);
        const before = await fx().stored(orgId);
        const words = definition('New words', [tile('Open', 't1'), tile('Another')]);
        const asked = await repo.saveVersion(ada, d._id, d, words);
        expect(asked).to.deep.equal({ unconfirmed: [{ tile: null, parts: ['title'] }, { tile: 't2', parts: ['added'] }], readers: 2 });
        expect(await fx().stored(orgId), 'nothing is written').to.deep.equal(before);
        expect(await titleFor(bob, d._id)).to.equal('My tickets');
        const saved = dashboardOf(await repo.saveVersion(ada, d._id, d, words, true));
        expect([saved.version, await titleFor(bob, d._id)]).to.deep.equal([2, 'New words']);
      });

      it('is not asked for what readers do not read: how wide, in which order, how often', async () => {
        const made = dashboardOf(await repo.create({ owner: ada, definition: definition('x', [tile('A'), tile('B')]) }));
        const d = await share(made, ada, bob);
        const [a, b] = d.definition!.data.tiles;
        const saved = dashboardOf(await repo.saveVersion(ada, d._id, d, changed(d, { refreshSeconds: 600, tiles: [b, { ...a, width: 'full' }] })));
        expect(saved.version).to.equal(2);
      });

      it('is not asked while nobody else reads it, an heir who was the only reader included', async () => {
        const d = await make();
        expect(dashboardOf(await repo.saveVersion(ada, d._id, d, definition('changed'))).version).to.equal(2);
        const heirs = await share(await make(eve), eve, bob);
        await repo.handOver(orgId, eve.userId, bob.userId, 'all');
        expect(dashboardOf(await repo.saveVersion(bob, heirs._id, heirs, definition('changed'))).version).to.equal(2);
      });

      it('an earlier version brought back is asked about like any change', async () => {
        const first = await make(ada, 'first words');
        const second = await share(dashboardOf(await repo.saveVersion(ada, first._id, first, definition('second words'))), ada, bob);
        const old = await repo.findVersion(ada, first._id, 1);
        expect(await repo.saveVersion(ada, first._id, second, old!.definition!.data)).to.have.property('unconfirmed');
        expect(await titleFor(bob, first._id)).to.equal('second words');
      });

      it('a save and a share of the same state: whichever comes second is told, and nobody reads the new words', async () => {
        const [b, c] = [someone(), someone()];
        const saved = await make(ada, 'agreed');
        dashboardOf(await repo.saveVersion(ada, saved._id, saved, definition('secret')));
        expect(await repo.setShares(ada, saved._id, saved, { add: [user(b)] })).to.equal('conflict');
        expect(await titleFor(b, saved._id)).to.equal(null);
        const shared = await make(ada, 'agreed');
        dashboardOf(await repo.setShares(ada, shared._id, shared, { add: [user(c)] }));
        expect(await repo.saveVersion(ada, shared._id, shared, definition('secret'))).to.equal('conflict');
        expect(await titleFor(c, shared._id)).to.equal('agreed');
      });

      it(`a save beside a share: no reader ever has a word the owner has not said yes to (${String(ROUNDS)} rounds)`, async () => {
        for (let i = 0; i < ROUNDS; i += 1) {
          const [a, b] = [someone(), someone()];
          const d = await make(a, 'agreed');
          // now one starts a little before the other, now the other
          const [saved, shared] = await Promise.all([
            wait(i % 3 === 1 ? 2 : 0).then(() => repo.saveVersion(a, d._id, d, definition('secret'))),
            wait(i % 3 === 2 ? 2 : 0).then(() => repo.setShares(a, d._id, d, { add: [user(b)] })),
          ]);
          expect([saved, shared].filter((x) => x === 'conflict'), 'one of the two is told').to.have.length(1);
          expect(await titleFor(b, d._id)).to.be.oneOf([null, 'agreed']);
          await repo.remove(a, d._id);
        }
      }).timeout(600_000);
    });

    describe('an administrator', () => {
      it('takes every reader off; it stays said who and when, until the owner shares again', async () => {
        const d = await share(await make(), ada, bob);
        const admin = someone();
        const before = Date.now();
        expect(await repo.unshareAll(orgId, d._id, admin.userId)).to.deep.equal({ ownerUserId: ada.userId, readers: 1 });
        const own = async (): Promise<DashboardDto> => (await opened(ada, d._id))?.dashboard as DashboardDto;
        const stopped = await own();
        expect(stopped.sharingStopped?.by).to.equal(admin.userId);
        expect(Number(stopped.sharingStopped?.at)).to.be.within(before - 5_000, Date.now() + 5_000);
        expect(await opened(bob, d._id)).to.equal(null);
        expect(await repo.erasePerson(orgId, admin.userId), 'the administrator leaves for good').to.equal(1);
        const after = await own();
        expect(after.sharingStopped).to.deep.equal({ by: null, at: stopped.sharingStopped?.at });
        expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(admin.userId);
        const less = dashboardOf(await repo.setShares(ada, d._id, after, { remove: [user(bob)] }));
        expect(less.sharingStopped, 'taking somebody off is no sharing').to.deep.equal(after.sharingStopped);
        expect((await share(less, ada, eve)).sharingStopped).to.equal(null);
      });

      it('sees that somebody shares, with how many and since when, and nothing else', async () => {
        const [one, two] = [await share(await make(ada, 'Layoffs'), ada, bob), await make(ada, 'Second')];
        await make(ada, 'Private');
        await wait(5);
        await share(two, ada, bob, eve);
        const of = (org: string, owner: DashboardPerson, skip = 0) => repo.listShared(org, owner.userId, { skip, limit: 10 });
        const { rows, total } = await of(orgId, ada);
        expect([total, rows.map((r) => [r._id, r.readers])]).to.deep.equal([2, [[two._id, 2], [one._id, 1]]]);
        for (const row of rows) expect(Object.keys(row).sort()).to.deep.equal(['_id', 'changedAt', 'ownerUserId', 'readers']);
        expect((await of(orgId, ada, 1)).rows.map((r) => r._id)).to.deep.equal([one._id]);
        expect(await of(orgId, bob), 'a reader shares nothing').to.deep.equal({ rows: [], total: 0 });
        const [heir, giver] = [someone(), someone()];
        const passed = await share(await make(giver, 'Passed on'), giver, heir, eve);
        await repo.handOver(orgId, giver.userId, heir.userId, 'all');
        expect((await of(orgId, heir)).rows.map((r) => [r._id, r.readers]), 'an heir who read it is no reader of their own').to.deep.equal([[passed._id, 1]]);
        expect((await of(fx().newId(), ada)).total, 'another organisation').to.equal(0);
        const times = async (): Promise<number[]> => (await of(orgId, ada)).rows.sort((a, b) => a.readers - b.readers).map((r) => Number(r.changedAt));
        const [oneAt = 0, twoAt = 0] = await times();
        dashboardOf(await repo.saveVersion(ada, one._id, one, definition('Layoffs'), true));
        await wait(5);
        await repo.erasePerson(orgId, eve.userId);
        const erased = (await of(orgId, ada)).rows;
        expect(erased.map((r) => [r._id, r.readers]), 'a reader who leaves for good changes who reads it, a save does not').to.deep.equal([[two._id, 1], [one._id, 1]]);
        expect(Number(erased[1]?.changedAt)).to.equal(oneAt);
        expect(Number(erased[0]?.changedAt)).to.be.greaterThan(twoAt);
        await repo.unshareAll(orgId, one._id, eve.userId);
        expect((await of(orgId, ada)).total).to.equal(1);
      });
    });
  });
}

/** Whether a unit of work holds what it has read: on every server of this store, on the one under test, or not. */
export type Holds = 'everywhere' | 'here' | 'nowhere';

/**
 * With the store's own accounts: who can be shared with, and what becomes of a share beside the removal of a reader. A case
 * about one way of holding is there for that one alone, so that none is skipped.
 */
export function describeSharingWithPeople(fx: () => LeavingFixture, holds: Holds): void {
  const whereHeld = holds === 'nowhere' ? null : it;
  const whereNotHeld = holds === 'nowhere' ? it : null;
  const whereAlwaysHeld = holds === 'everywhere' ? it : null;

  describe('sharing with the people of an organisation', () => {
    let orgId: string;
    let admin: string;
    let ada: DashboardPerson;

    const as = <T>(fn: () => Promise<T>): Promise<T> => fx().as(orgId, fn);
    const make = (): Promise<DashboardDto> => as(async () => dashboardOf(await getDashboardRepository().create({ owner: ada, definition: definition('x') })));
    const share = (d: DashboardDto, ...people: string[]) =>
      as(async () => {
        const shared = await shareWith(ada, d._id, d, people, fx().rsAvailable);
        return shared !== null && typeof shared === 'object' ? shared.dashboard : shared;
      });
    const atomic = (): boolean => docStore.unitsAreAtomic(fx().rsAvailable);
    const readersNow = async (d: DashboardDto): Promise<string[]> => {
      const now = await as(() => getDashboardRepository().findOpenable(ada, d._id));
      return now?.relation === 'owner' ? now.dashboard.shares.map((s) => s.principal.id).sort() : [];
    };
    /** Runs `fn` while `before` comes in front of the first call of this method, and `after` behind it. */
    const around = async <T>(method: string, { before, after }: { before?: () => Promise<void>; after?: () => Promise<void> }, fn: () => Promise<T>): Promise<T> => {
      const real = getDashboardRepository();
      let met = false;
      setDashboardRepository(
        new Proxy(real, {
          get: (target, name) => {
            const call = Reflect.get(target, name) as unknown;
            if (typeof call !== 'function') return call;
            return async (...args: unknown[]) => {
              const first = name === method && !met;
              if (first) met = true;
              if (first) await before?.();
              const answer: unknown = await (call as (...a: unknown[]) => unknown).apply(target, args);
              if (first) await after?.();
              return answer;
            };
          },
        }),
      );
      try {
        return await fn();
      } finally {
        setDashboardRepository(real);
        expect(met, `${method} was called`).to.equal(true);
      }
    };
    /** Something that is started from out here, when it is told to: called inside a unit of work it would join it. */
    const later = (what: () => Promise<unknown>): { start: () => void; done: Promise<void>; isDone: () => boolean } => {
      let start = (): void => undefined;
      let ended = false;
      const done = new Promise<void>((resolve) => (start = resolve)).then(what).then(() => {
        ended = true;
      });
      return { start: () => start(), done, isDone: () => ended };
    };
    const removeForGood = (userId: string): Promise<void> =>
      as(async () => {
        const removed = await getUserRepository().markDeleted(orgId, userId, { heirUserId: admin, handedOverProjects: [], deletedBy: admin });
        if (!removed) throw new Error('not removed');
        await eraseUserDocs({ ...removed, purge: { heirUserId: admin, requestedAt: 1 } }, new Date(removed.deletedAt ?? 0));
      });

    before(() => {
      setDashboardRepository();
      setUserRepository();
      setDashboardSharing({ available: () => Promise.resolve(true) });
    });
    after(() => setDashboardSharing());

    beforeEach(async () => {
      orgId = await fx().newOrg();
      admin = await fx().account(orgId, 'admin');
      ada = { orgId, userId: await fx().account(orgId, 'member') };
    });

    it('takes live members only, all of them or none', async () => {
      const [bob, gone] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      await removeForGood(gone);
      const elsewhere = await fx().account(await fx().newOrg(), 'member');
      const d = await make();
      for (const stranger of [gone, elsewhere, 'f'.repeat(24), 'nobody']) expect(await share(d, bob, stranger), stranger).to.equal('not-members');
      expect(((await fx().stored(orgId))[0] as { shares?: unknown[] }).shares ?? []).to.have.length(0);
      const shared = dashboardOf(await share(d, bob, admin, bob.toUpperCase()));
      expect(shared.shares.map((s) => s.principal.id).sort()).to.deep.equal([bob, admin].sort());
      expect(await share(d, bob), 'seen before the last change').to.equal('conflict');
      // Bob reads it, and names somebody who is no member: he learns that it is not his, and nothing about them.
      for (const id of [d._id, 'f'.repeat(24)])
        expect(await as(() => shareWith({ orgId, userId: bob }, id, shared, [gone], fx().rsAvailable)), id).to.equal(null);
    });

    it('nobody who cannot sign in, and no service account; and says who is new to it', async () => {
      const d = await make();
      for (const state of ['disabled', 'a service account'] as const) {
        const [bob, other] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
        await fx().become(orgId, other, state);
        expect(await share(d, bob, other), state).to.equal('not-members');
        expect(await share(d, other), state).to.equal('not-members');
      }
      expect(await readersNow(d)).to.deep.equal([]);
      const [bob, eve] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const added = async (at: DashboardDto, ...people: string[]): Promise<[DashboardDto, string[]]> => {
        const shared = await as(() => shareWith(ada, at._id, at, people, fx().rsAvailable));
        if (shared === null || typeof shared === 'string') throw new Error(String(shared));
        return [shared.dashboard, shared.added.sort()];
      };
      const [first, one] = await added(d, bob, ada.userId);
      const [second, two] = await added(first, bob.toUpperCase(), eve);
      const [, none] = await added(second, bob);
      expect([one, two, none]).to.deep.equal([[bob], [eve], []]);
    });

    whereHeld?.('a stop beside a share that is not written yet waits for it, and takes that reader off too', async () => {
      const [bob, eve] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = dashboardOf(await share(await make(), bob));
      const stop = later(() => as(() => getDashboardRepository().unshareAll(orgId, d._id, admin)));
      await around('setShares', { after: async () => (stop.start(), wait(500)) }, () => share(d, eve));
      await stop.done;
      expect(await readersNow(d)).to.deep.equal([]);
    });

    whereNotHeld?.('somebody who leaves after the share is written, where nothing holds them: nobody was added, whoever read it before still does', async () => {
      const [bob, eve, dan] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = dashboardOf(await share(await make(), dan));
      const leave = async (): Promise<void> => {
        await removeForGood(eve);
        // A save in between: what the share saw is not there any more, so taking them off has to look again.
        const now = await getDashboardRepository().findOpenable(ada, d._id);
        if (now?.relation === 'owner') await getDashboardRepository().saveVersion(ada, d._id, now.dashboard, now.dashboard.definition?.data, true);
      };
      expect(await around('setShares', { after: leave }, () => share(d, bob, eve, dan))).to.equal('not-members');
      expect(await readersNow(d)).to.deep.equal([dan]);
    });

    whereNotHeld?.('a share whose second look at the people fails: it fails, and nobody reads it from that', async () => {
      const [bob, dan] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = dashboardOf(await share(await make(), dan));
      const real = getUserRepository();
      let looks = 0;
      setUserRepository(
        new Proxy(real, {
          get: (target, name) => {
            const call = Reflect.get(target, name) as unknown;
            if (typeof call !== 'function') return call;
            return (...args: unknown[]): unknown => {
              if (name === 'holdLivePeople' && (looks += 1) === 2) return Promise.reject(new Error('the store went away'));
              return (call as (...a: unknown[]) => unknown).apply(target, args);
            };
          },
        }),
      );
      const failed = await share(d, bob, dan).catch((error: unknown) => error).finally(() => setUserRepository(real));
      expect(failed).to.be.an('error').with.property('message', 'the store went away');
      expect(looks).to.equal(2);
      expect(await readersNow(d)).to.deep.equal([dan]);
    });

    whereNotHeld?.('somebody who leaves while it passes to another owner: its new owner does not get a reader from the share that failed', async () => {
      const [bob, eve, dan, heir] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = dashboardOf(await share(await make(), dan));
      const passOn = async (): Promise<void> => {
        await removeForGood(eve);
        expect(await getDashboardRepository().handOver(orgId, ada.userId, heir, 'all')).to.equal(1);
      };
      expect(await around('setShares', { after: passOn }, () => share(d, bob, eve))).to.equal('not-members');
      const now = await as(() => getDashboardRepository().findOpenable({ orgId, userId: heir }, d._id));
      expect(now?.relation === 'owner' && now.dashboard.shares.map((s) => s.principal.id)).to.deep.equal([dan]);
    });

    it('takes back what one share gave, whoever owns it by then, and nothing that was given before or since', async () => {
      const [bob, eve, dan, heir] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const repo = getDashboardRepository();
      const give = (d: DashboardDto, shareId: string, ...people: string[]): Promise<DashboardDto> =>
        as(async () => dashboardOf(await repo.setShares(ada, d._id, d, { add: people.map((id) => ({ type: 'user', id })), shareId })));
      const d = await give(await give(dashboardOf(await share(await make(), heir)), 's-1', dan), 's-2', bob, eve, dan);
      const readers = async (): Promise<[string[], number]> => {
        const now = await as(() => repo.findOpenable({ orgId, userId: heir }, d._id));
        return now?.relation === 'owner' ? [now.dashboard.shares.map((s) => s.principal.id).sort(), now.dashboard.shareRevision] : [[], -1];
      };
      await as(() => repo.handOver(orgId, ada.userId, heir, 'all'));
      const revision = d.shareRevision;
      await as(() => repo.takeBackShare(orgId, d._id, { shareId: 's-3', gone: [] }));
      expect(await readers(), 'of another share').to.deep.equal([[bob, eve, dan, heir].sort(), revision]);
      const elsewhere = await fx().newOrg();
      await fx().as(elsewhere, () => repo.takeBackShare(elsewhere, d._id, { shareId: 's-2', gone: [bob] }));
      expect(await readers(), 'of another organisation').to.deep.equal([[bob, eve, dan, heir].sort(), revision]);
      await as(() => repo.takeBackShare(orgId, d._id, { shareId: 's-2', gone: [] }));
      expect(await readers(), 'whoever read it before still does').to.deep.equal([[dan, heir].sort(), revision + 1]);
      await as(() => repo.takeBackShare(orgId, d._id, { shareId: 's-2', gone: [dan.toUpperCase()] }));
      expect(await readers(), 'whoever left goes from before as well').to.deep.equal([[heir], revision + 2]);
    });

    it('a share that fails before it writes takes nobody off, also when somebody was given it in the same moment', async () => {
      const [bob, real] = [await fx().account(orgId, 'member'), getUserRepository()];
      const d = await make();
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] });
      const other = later(() => as(() => getDashboardRepository().setShares(ada, d._id, d, { add: [{ type: 'user', id: bob }] })));
      const holdLivePeople = async (): Promise<never> => {
        other.start();
        await other.done;
        throw new Error('the store went away');
      };
      setUserRepository(new Proxy(real, { get: (target, name) => (name === 'holdLivePeople' ? holdLivePeople : (Reflect.get(target, name) as unknown)) }));
      const failed = await share(d, bob)
        .catch((error: unknown) => error)
        .finally(() => (setUserRepository(real), clock.restore()));
      expect(failed).to.be.an('error').with.property('message', 'the store went away');
      expect(await readersNow(d)).to.deep.equal([bob]);
    });

    it('a share whose answer is lost once it is written for good: it fails, and nobody reads it from that', async () => {
      const [bob, dan] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = dashboardOf(await share(await make(), dan));
      let written: string[] = [];
      const unit = sinon.stub(docStore, 'createUnitOfWork').callsFake((rsAvailable) => {
        const real = unit.wrappedMethod(rsAvailable);
        const run = async (fn: Parameters<typeof real.run>[0]): Promise<never> => {
          await real.run(fn);
          written = await readersNow(d);
          throw new Error('the connection ended');
        };
        return { run } as unknown as typeof real;
      });
      const failed = await share(d, bob, dan)
        .catch((error: unknown) => error)
        .finally(() => unit.restore());
      expect(failed).to.be.an('error').with.property('message', 'the connection ended');
      expect(written, 'it was written').to.deep.equal([bob, dan].sort());
      expect(await readersNow(d)).to.deep.equal([dan]);
    });

    whereNotHeld?.('whoever is given it anew before such a share is taken back keeps it', async () => {
      const [bob, eve] = [await fx().account(orgId, 'member'), await fx().account(orgId, 'member')];
      const d = await make();
      const leaveAndGiveAnew = async (): Promise<void> => {
        await removeForGood(eve);
        for (const change of ['remove', 'add'] as const) {
          const now = await getDashboardRepository().findOpenable(ada, d._id);
          if (now?.relation === 'owner') dashboardOf(await getDashboardRepository().setShares(ada, d._id, now.dashboard, { [change]: [{ type: 'user', id: bob }] }));
        }
      };
      // All of it in one moment: a share is known by its id, never by its time.
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] });
      expect(await around('setShares', { after: leaveAndGiveAnew }, () => share(d, bob, eve)).finally(() => clock.restore())).to.equal('not-members');
      expect(await readersNow(d)).to.deep.equal([bob]);
    });

    describe('a copy, which stays with whoever made it', () => {
      const copyOf = (d: DashboardDto, userId: string, repeatKey?: string) =>
        as(() => makeCopy({ orgId, userId }, { id: d._id, version: d.version }, { definition: definition('Copied'), repeatKey }, fx().rsAvailable));
      const copies = async (userId: string): Promise<number> => (await as(() => getDashboardRepository().list({ orgId, userId }, { skip: 0, limit: 10 }))).total;
      const ends: Record<string, (d: DashboardDto, reader: string) => Promise<unknown>> = {
        'taken off': (d, reader) => getDashboardRepository().setShares(ada, d._id, d, { remove: [{ type: 'user', id: reader }] }),
        stopped: (d) => getDashboardRepository().unshareAll(orgId, d._id, admin),
        deleted: (d) => getDashboardRepository().remove(ada, d._id),
      };
      for (const [how, end] of Object.entries(ends)) {
        it(`${how} before it is written: there is none`, async () => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          await as(() => end(d, bob));
          expect(await copyOf(d, bob)).to.equal(null);
          expect(await copies(bob)).to.equal(0);
        });

        it(`${how} at the moment it is written: that waits for the copy, or there is none`, async () => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          const ending = later(() => as(() => end(d, bob)));
          let waited = false;
          const made = await around('create', { before: async () => (ending.start(), Promise.race([ending.done, wait(700)])), after: async () => void (waited = !ending.isDone()) }, () => copyOf(d, bob));
          await ending.done;
          expect(waited, 'held until it was written').to.equal(atomic());
          expect([made !== null, await copies(bob)]).to.deep.equal(atomic() ? [true, 1] : [false, 0]);
          expect(await as(() => getDashboardRepository().findOpenable({ orgId, userId: bob, principals: [{ type: 'user', id: bob }] }, d._id))).to.equal(null);
        });
      }

      it('of a version that is no longer there: refused; of the own one, and with one key five times at once: one copy', async () => {
        const bob = await fx().account(orgId, 'member');
        const d = dashboardOf(await share(await make(), bob));
        const saved = dashboardOf(await as(() => getDashboardRepository().saveVersion(ada, d._id, d, definition('Newer'), true)));
        expect(await copyOf(d, bob)).to.equal('conflict');
        const made = await Promise.all(Array.from({ length: 5 }, () => copyOf(saved, bob, 'one-key')));
        expect(new Set(made.map((m) => (m !== null && typeof m === 'object' ? m._id : m))).size).to.equal(1);
        expect(await copies(bob)).to.equal(1);
        expect(await copyOf(saved, ada.userId)).to.have.property('version', 1);
        const now = await as(() => getDashboardRepository().findOpenable(ada, d._id));
        expect(now?.relation === 'owner' && [now.dashboard.version, now.dashboard.shareRevision], 'a copy leaves no trace in it').to.deep.equal([2, 1]);
      });

      describe('where nothing is held, until access was looked at again', () => {
        const BROKEN = 'the store does not answer';
        const breaks = async (): Promise<never> => Promise.reject(new Error(BROKEN));
        const viewer = (userId: string): DashboardViewer => ({ orgId, userId, principals: [{ type: 'user', id: userId }] });
        const theirs = async (userId: string): Promise<Array<{ id: string; owner?: unknown }>> =>
          ((await fx().stored(orgId)) as Array<{ id: unknown; owner?: unknown }>).filter((d) => String(d.owner) === userId).map((d) => ({ ...d, id: String(d.id) }));
        /** A copy that was written, and then nothing more was done about it. */
        const stopped = async (): Promise<{ d: DashboardDto; bob: string; left: string }> => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          const said = await around('findOpenable', { before: breaks }, () => copyOf(d, bob, 'one-key')).then(() => 'made', (e: Error) => e.message);
          expect(said).to.equal(BROKEN);
          const [left, ...more] = await theirs(bob);
          expect(more).to.deep.equal([]);
          return { d, bob, left: left!.id };
        };

        whereNotHeld?.('no way to read or change a dashboard finds it, and it goes by itself within the hour', async () => {
          const { bob, left } = await stopped();
          const [repo, me] = [getDashboardRepository(), { orgId, userId: bob }];
          const seen = { version: 1, shareRevision: 0 };
          const answers = await as(async () => [
            await repo.findOpenable(viewer(bob), left),
            await repo.holdOpenable(viewer(bob), left),
            await repo.findVersion(me, left, 1),
            await repo.saveVersion(me, left, seen, definition('Mine'), true),
            await repo.setShares(me, left, seen, { add: [{ type: 'user', id: admin }] }),
            (await repo.list(me, { skip: 0, limit: 10 })).total,
            (await repo.list(me, { skip: 0, limit: 10 })).rows.length,
            (await repo.findOpenableSummaries(viewer(bob), [left])).length,
            (await repo.history(me, left)).length,
            await repo.remove(me, left),
            await repo.handOver(orgId, bob, admin, 'all'),
          ]);
          expect(answers).to.deep.equal([null, null, null, null, null, 0, 0, 0, 0, false, 0]);
          const [there] = (await theirs(bob)) as Array<{ pendingUntil?: Date }>;
          const left_ms = new Date(there!.pendingUntil!).getTime() - Date.now();
          expect(left_ms).to.be.within(1, 3_600_000);
          await as(() => repo.erasePerson(orgId, bob));
          expect(await theirs(bob), 'an erase finds it').to.deep.equal([]);
        });

        whereAlwaysHeld?.('where a unit of work holds it, a store writes none that waits', async () => {
          const bob = await fx().account(orgId, 'member');
          const said = await as(() => getDashboardRepository().create({ owner: { orgId, userId: bob }, definition: definition('Copied'), pending: true })).then(() => 'made', (e: Error) => e.message);
          expect(said).to.equal('this store writes no pending dashboard');
          expect(await theirs(bob)).to.deep.equal([]);
        });

        whereNotHeld?.('the same request again makes it, once', async () => {
          const { d, bob, left } = await stopped();
          const own = await as(() => getDashboardRepository().create({ owner: { orgId, userId: bob }, definition: definition('Copied'), repeatKey: 'one-key' }));
          expect(own, 'another request with the key').to.equal('key-reused');
          const [again, once] = [await copyOf(d, bob, 'one-key'), await copyOf(d, bob, 'one-key')];
          expect(again).to.include({ _id: left }).and.not.have.any.keys('repeated', 'pending');
          expect(once).to.include({ _id: left, repeated: true });
          expect(await copies(bob)).to.equal(1);
        });

        whereNotHeld?.('taken off meanwhile, and it cannot be deleted either: the answer is the same, and nothing shows it', async () => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          const taken = async (): Promise<void> => {
            await as(() => ends['taken off']!(d, bob));
          };
          const made = await around('settle', { before: breaks }, () => around('create', { after: taken }, () => copyOf(d, bob, 'one-key')));
          expect(made).to.equal(null);
          expect([await copies(bob), (await theirs(bob)).length]).to.deep.equal([0, 1]);
          expect(await copyOf(d, bob, 'one-key')).to.equal(null);
        });

        whereNotHeld?.('two requests with one key, one inside the other: one made it, the other found it made', async () => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          let first: unknown;
          const beside = async (): Promise<void> => {
            first = await copyOf(d, bob, 'one-key');
          };
          const second = await around('settle', { before: beside }, () => copyOf(d, bob, 'one-key'));
          expect(first).to.have.property('version', 1).and.not.have.property('repeated');
          expect(second).to.include({ repeated: true, _id: (first as DashboardDto)._id });
          expect(await copies(bob)).to.equal(1);
        });

        whereNotHeld?.('opened by the same request beside it, it stays when this one finds the access gone', async () => {
          const bob = await fx().account(orgId, 'member');
          const d = dashboardOf(await share(await make(), bob));
          let other: unknown;
          const beside = async (): Promise<void> => {
            const real = getDashboardRepository();
            setDashboardRepository(plain);
            other = await copyOf(d, bob, 'one-key').finally(() => setDashboardRepository(real));
            await as(() => ends['taken off']!(d, bob));
          };
          const plain = getDashboardRepository();
          expect(await around('create', { after: beside }, () => copyOf(d, bob, 'one-key'))).to.equal(null);
          expect(other).to.have.property('version', 1);
          expect(other, 'it is new, for the audit').to.not.have.property('repeated');
          expect(await copies(bob)).to.equal(1);
        });
      });

      it('beside other copies and new dashboards of the same person: each is made once, and has a place of its own', async () => {
        const bob = await fx().account(orgId, 'member');
        const sources = await Promise.all(Array.from({ length: 6 }, async () => dashboardOf(await share(await make(), bob))));
        const own = (): Promise<DashboardDto> => as(async () => dashboardOf(await getDashboardRepository().create({ owner: { orgId, userId: bob }, definition: definition('Own') })));
        const made = await Promise.all(sources.flatMap((d) => [copyOf(d, bob), own()]));
        expect(new Set(made.map((m) => (m !== null && typeof m === 'object' ? m._id : m))).size).to.equal(12);
        const places = ((await fx().stored(orgId)) as Array<{ owner?: unknown; place?: unknown }>).filter((d) => String(d.owner) === bob).map((d) => Number(d.place));
        expect(places.sort((x, y) => x - y)).to.deep.equal(Array.from({ length: 12 }, (_, n) => n + 1));
      });
    });

    it('a person removed and erased after the share has looked at them, and before it is written: nothing of them is left', async () => {
      const bob = await fx().account(orgId, 'member');
      const d = await make();
      const real = getDashboardRepository();
      // Started from out here: a call made inside the share would join its unit of work, and not run beside it.
      let atTheWrite = (): void => undefined;
      const removal = new Promise<void>((resolve) => (atTheWrite = resolve)).then(() => removeForGood(bob));
      let reached = false;
      setDashboardRepository(
        new Proxy(real, {
          get: (target, name) => {
            const method = Reflect.get(target, name) as unknown;
            if (typeof method !== 'function') return method;
            return async (...args: unknown[]) => {
              if (name === 'setShares' && !reached) {
                reached = true;
                atTheWrite();
                // long enough to be done, unless the share holds the account
                await Promise.race([removal, wait(1_500)]);
              }
              return (method as (...a: unknown[]) => unknown).apply(target, args);
            };
          },
        }),
      );
      try {
        await share(d, bob);
        await removal;
      } finally {
        setDashboardRepository(real);
      }
      expect(reached, 'the share came to its write').to.equal(true);
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(bob);
    });

    it('a person removed and erased after the share has read the dashboard, and before it looks at them: refused, and nothing of them is left', async () => {
      const bob = await fx().account(orgId, 'member');
      const d = await make();
      expect(await around('findOpenable', { after: () => removeForGood(bob) }, () => share(d, bob))).to.equal('not-members');
      expect(JSON.stringify(await fx().stored(orgId))).to.not.contain(bob);
    });

    it('a share beside the removal and the erase of that person: however they meet, nothing of them is left', async () => {
      for (let i = 0; i < 12; i += 1) {
        const bob = await fx().account(orgId, 'member');
        const d = await make();
        const [shared] = await Promise.all([wait((i % 6) * 2).then(() => share(d, bob)), removeForGood(bob)]);
        expect(JSON.stringify(await fx().stored(orgId)), `round ${String(i)}: ${typeof shared === 'string' ? shared : 'shared'}`).to.not.contain(bob);
      }
    }).timeout(300_000);
  });
}
