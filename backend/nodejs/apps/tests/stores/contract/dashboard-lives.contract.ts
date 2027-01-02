/**
 * An organisation lives at random: dashboards are made, shared, taken back, stopped and deleted while people are removed, restored
 * and erased, one step or two at once. After each, who may open what is what a model of the shares says, and nothing kept names
 * somebody who was erased. DASHBOARD_LIVES asks for more; a failure names its life, which DASHBOARD_LIFE_SEED replays.
 */
import { randomInt } from 'node:crypto';
import { expect } from 'chai';
import { getDashboardRepository, type DashboardDto } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { eraseUserDocs } from '../../../src/modules/user_management/janitor/user-purge.task';
import { giveBackDashboards, handOverDashboards } from '../../../src/modules/user_management/services/user-lifecycle.service';
import { shareWith } from '../../../src/ee/modules/dashboard-sharing/services/sharing';
import { definition } from './dashboard.contract';
import type { LeavingFixture } from './dashboard-leaving.contract';

const STEPS = 45;
const SEEDS = process.env.DASHBOARD_LIFE_SEED
  ? [Number(process.env.DASHBOARD_LIFE_SEED)]
  : Array.from({ length: Number(process.env.DASHBOARD_LIVES ?? 2) }, () => randomInt(1 << 30));

const user = (id: string) => ({ type: 'user' as const, id });
/** mulberry32: whole numbers below `n`, the same for the same seed. */
const generator = (seed: number) => (n: number): number => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) % n;
};
/** Who was given each dashboard and still has it. */
type Shares = Map<string, Set<string>>;
interface Done {
  name: string;
  effect: (shares: Shares) => void;
}
const copyOf = (shares: Shares): Shares => new Map([...shares].map(([id, who]) => [id, new Set(who)]));
const done = <T>(answer: T): answer is Exclude<T, string | null> => answer !== null && typeof answer !== 'string';

export function describeDashboardLives(fx: () => LeavingFixture): void {
  describe('shares while people come and go', () => {
    for (const seed of SEEDS)
      it(`life ${String(seed)}`, async () => {
        const below = generator(seed);
        const one = <T>(of: readonly T[]): T => of[below(of.length)]!;
        const orgId = await fx().newOrg();
        const as = <T>(fn: () => Promise<T>): Promise<T> => fx().as(orgId, fn);
        const admin = await fx().account(orgId, 'admin');
        const people = [admin];
        while (people.length < 5) people.push(await fx().account(orgId, 'member'));
        const state = new Map(people.map((p) => [p, 'live']));
        const ids: string[] = [];
        const label = (id: string): string => (people.includes(id) ? `P${String(people.indexOf(id))}` : `D${String(ids.indexOf(id))}`);
        const said: string[] = [];
        const repo = getDashboardRepository;
        const users = getUserRepository;

        /** As whoever owns it now has it. */
        const current = async (id: string): Promise<DashboardDto | null> => {
          for (const userId of people) {
            const got = await repo().findOpenable({ orgId, userId }, id);
            if (got?.relation === 'owner') return got.dashboard;
          }
          return null;
        };
        const make = async (): Promise<Done> => {
          const owner = one(people.filter((p) => state.get(p) === 'live'));
          const made = await as(() => repo().create({ owner: { orgId, userId: owner }, definition: definition('x') }));
          if (typeof made === 'string') throw new Error(made);
          ids.push(made._id);
          return { name: `${label(owner)} makes ${label(made._id)}`, effect: (s) => void s.set(made._id, new Set()) };
        };
        const STEP: Record<string, () => Promise<Done | null>> = {
          share: async () => {
            const id = one(ids);
            const d = await as(() => current(id));
            if (!d || state.get(d.ownerUserId) !== 'live') return null;
            const who = [one(people), one(people)];
            const got = await as(() => shareWith({ orgId, userId: d.ownerUserId }, id, d, who, fx().rsAvailable));
            return {
              name: `${label(d.ownerUserId)} shares ${label(id)} with ${who.map(label).join()}: ${done(got) ? 'done' : String(got)}`,
              effect: (s) => { if (done(got)) who.filter((w) => w !== d.ownerUserId).forEach((w) => s.get(id)?.add(w)); },
            };
          },
          unshare: async () => {
            const id = one(ids);
            const d = await as(() => current(id));
            if (!d || d.shares.length === 0) return null;
            const reader = one(d.shares).principal.id;
            const got = await as(() => repo().setShares({ orgId, userId: d.ownerUserId }, id, d, { remove: [user(reader)] }));
            return { name: `${label(id)} is taken from ${label(reader)}: ${done(got) ? 'done' : String(got)}`, effect: (s) => { if (done(got)) s.get(id)?.delete(reader); } };
          },
          stop: async () => {
            const id = one(ids);
            const got = await as(() => repo().unshareAll(orgId, id, admin));
            return { name: `the sharing of ${label(id)} is stopped: ${String(got !== null)}`, effect: (s) => { if (got) s.get(id)?.clear(); } };
          },
          remove: async () => {
            const p = one(people.slice(1));
            if (state.get(p) !== 'live') return null;
            await as(async () => handOverDashboards((await users().markDeleted(orgId, p, { heirUserId: admin, handedOverProjects: [], deletedBy: admin }))!, fx().rsAvailable));
            state.set(p, 'removed');
            return { name: `${label(p)} is removed`, effect: () => undefined };
          },
          restore: async () => {
            const p = one(people.slice(1));
            if (state.get(p) !== 'removed') return null;
            await as(async () => {
              expect(await users().noteClosed(orgId, await users().prepareReturn(orgId, [p]))).to.equal(true);
              const [back] = await users().restoreByEmails(orgId, [(await users().getAny(orgId, p))!.email]);
              expect(await giveBackDashboards(orgId, p, back!.purge)).to.equal(true);
              await users().setOpenRestore(orgId, p, back!.purge!.restoredAt!, null);
            });
            state.set(p, 'live');
            return { name: `${label(p)} is restored`, effect: () => undefined };
          },
          erase: async () => {
            const p = one(people.slice(1));
            if (state.get(p) !== 'removed') return null;
            await as(async () => {
              const gone = (await users().getAny(orgId, p))!;
              await eraseUserDocs({ ...gone, purge: { heirUserId: admin, requestedAt: 1 } } as never, new Date(gone.deletedAt ?? 0));
            });
            state.set(p, 'erased');
            return { name: `${label(p)} is erased`, effect: (s) => s.forEach((who) => who.delete(p)) };
          },
          delete: async () => {
            const id = one(ids);
            const d = await as(() => current(id));
            if (!d) return null;
            const gone = await as(() => repo().remove({ orgId, userId: d.ownerUserId }, id));
            return { name: `${label(id)} is deleted: ${String(gone)}`, effect: (s) => { if (gone) s.delete(id); } };
          },
        };

        /** Who reads what now, as the store answers each of them. */
        const readers = async (): Promise<string> => {
          const found: string[] = [];
          for (const id of ids)
            for (const p of people) {
              const got = await repo().findOpenable({ orgId, userId: p, principals: [user(p)] }, id);
              if (got?.relation === 'reader') found.push(`${label(id)} ${label(p)}`);
              if (state.get(p) === 'erased') expect(got, `${label(p)} was erased and opens ${label(id)}\n${said.join('\n')}`).to.equal(null);
            }
          return found.sort().join('; ');
        };
        const expected = (shares: Shares, owners: Map<string, string>): string =>
          [...shares]
            .filter(([id]) => owners.has(id))
            .flatMap(([id, who]) => [...who].filter((w) => w !== owners.get(id)).map((w) => `${label(id)} ${label(w)}`))
            .sort()
            .join('; ');

        let model: Shares = new Map();
        for (let n = 0; n < 3; n += 1) (await make()).effect(model);
        const deck = ['share', 'share', 'share', 'share', 'unshare', 'unshare', 'stop', 'remove', 'remove', 'restore', 'restore', 'erase', 'delete'];
        for (let n = 0; n < STEPS; n += 1) {
          if (ids.length < 5 && below(4) === 0) {
            const made = await make();
            made.effect(model);
            said.push(made.name);
          }
          // Never two that change an account: the application takes turns there.
          const steps = below(3) === 0 ? [one(deck.slice(0, 8)), one(['share', 'share', 'unshare', 'stop', 'delete'])] : [one(deck)];
          const did = (await Promise.all(steps.map((step) => STEP[step]!()))).filter((d) => d !== null);
          said.push(did.map((d) => d.name).join('  beside  ') || '-');
          const orders = [did, [...did].reverse()].map((order) => {
            const shares = copyOf(model);
            for (const { effect } of order) effect(shares);
            return shares;
          });
          const owners = new Map<string, string>();
          for (const id of ids) {
            const d = await as(() => current(id));
            if (d) owners.set(id, d.ownerUserId);
          }
          const got = await as(readers);
          const fits = orders.find((shares) => expected(shares, owners) === got);
          if (!fits) expect.fail(`read now: ${got}\nshould be ${orders.map((s) => expected(s, owners)).join('\n       or ')}\n${said.join('\n')}`);
          model = fits;
          const kept = JSON.stringify(await fx().stored(orgId));
          for (const p of people) if (state.get(p) === 'erased') expect(kept, `${label(p)} was erased and is kept\n${said.join('\n')}`).to.not.contain(p);
        }
      }).timeout(300_000);
  });
}
