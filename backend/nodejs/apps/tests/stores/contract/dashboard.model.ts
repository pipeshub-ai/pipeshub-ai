/**
 * Random worlds against a model of what the dashboard repository promises, written from its interface and not from a store: two
 * organisations with the same five people, ninety steps, and after each step everything that is stored compared with the model.
 * A world is made from its seed, which is in the name of the test: `DASHBOARD_SEED=<seed>` runs that one again.
 */
import { randomInt } from 'node:crypto';
import { expect } from 'chai';
import { KEPT_HAND_OVERS, KEPT_VERSIONS, type DashboardRepository } from '../../../src/libs/repositories/dashboard';
import { definition, tile, type DashboardFixture } from './dashboard.contract';

const WORLDS = 4;
const STEPS = 90;

interface Kept {
  id: string;
  org: string;
  owner: string;
  version: number;
  shareRevision: number;
  title: string;
  savedBy: string | null;
  versions: { version: number; title: string; savedBy: string | null }[];
  shares: { id: string; by: string | null }[];
  handOvers: (string | null)[];
  stoppedBy: string | null;
  key: string | null;
  /** The title the key was used for. */
  keyTitle: string | null;
}

/** A small generator with a seed: the numbers of `Math.random` cannot be had again. */
const generator = (from: number) => {
  let seed = from;
  return (below: number): number => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) % below;
  };
};

type Doc = Record<string, any>;
/** What `fromStore` compares: the store's id object and its text are the same person. */
const text = (v: { toString(): string } | null | undefined): string | null => v?.toString() ?? null;
const fromStore = (d: Doc): Omit<Kept, 'keyTitle'> => ({
  id: String(d.id),
  org: String(d.org),
  owner: String(d.owner),
  version: d.version,
  shareRevision: d.shareRevision,
  title: d.definition.title,
  savedBy: text(d.savedBy),
  versions: (d.versions ?? []).map((v: Doc) => ({ version: v.version, title: v.definition.title, savedBy: text(v.savedBy) })),
  shares: (d.shares ?? []).map((s: Doc) => ({ id: String(s.principalId), by: text(s.sharedBy) })),
  handOvers: (d.handOvers ?? []).map((h: Doc) => text(h.userId)),
  stoppedBy: text(d.sharingStoppedBy),
  key: d.repeatKey ?? null,
});
const byId = (a: { id: string }, b: { id: string }): number => (a.id < b.id ? -1 : 1);

export function describeDashboardModel(fx: () => DashboardFixture): void {
  describe('the dashboard repository in random worlds', () => {
    const given = process.env.DASHBOARD_SEED;
    const seeds = given ? [Number(given)] : Array.from({ length: WORLDS }, () => randomInt(1 << 30));
    for (const seed of seeds)
      it(`does what the model says, seed ${String(seed)}`, async () => {
        const repo: DashboardRepository = fx().repo;
        const pick = generator(seed);
        const one = <T>(of: readonly T[]): T | undefined => of[pick(of.length || 1)];
        const orgs = [fx().newId(), fx().newId()];
        const people = Array.from({ length: 5 }, () => fx().newId());
        const person = (): string => one(people) as string;
        const reader = (id: string) => ({ type: 'user' as const, id });
        let world: Kept[] = [];
        const said: string[] = [];

        /** Moves on, as a hand-over and a give-back do: the earlier versions and the repeat key stay behind. */
        const pass = (d: Kept, owner: string, handOvers: (string | null)[]): void => {
          Object.assign(d, { owner, handOvers, versions: [], key: null, keyTitle: null });
        };

        const steps: Record<string, (org: string, a: string, d: Kept | undefined, allowed: boolean) => Promise<string>> = {
          create: async (org, a) => {
            const title = `T${String(pick(4))}`;
            const key = pick(2) ? `k${String(pick(3))}` : null;
            const first = world.find((d) => key !== null && d.org === org && d.owner === a && d.key === key);
            const got = await repo.create({ owner: { orgId: org, userId: a }, definition: definition(title), ...(key === null ? {} : { repeatKey: key }) });
            if (first) expect(typeof got === 'string' ? got : got._id).to.equal(first.keyTitle === title ? first.id : 'key-reused');
            else if (typeof got === 'string') throw new Error(got);
            else
              world.push({ id: got._id, org, owner: a, version: 1, shareRevision: 0, title, savedBy: a, versions: [], shares: [], handOvers: [], stoppedBy: null, key, keyTitle: key && title });
            return `${title} ${String(key)}`;
          },
          save: async (org, a, d, allowed) => {
            if (!d) return '-';
            const [title, late] = [`T${String(pick(4))}`, pick(6) === 0];
            const seen = { version: d.version + (late ? 1 : 0), shareRevision: d.shareRevision };
            const confirmed = pick(2) === 0;
            const got = await repo.saveVersion({ orgId: org, userId: a }, d.id, seen, definition(title, [tile('Open', 't1')]), confirmed);
            const readers = d.shares.filter((s) => s.id !== a).length;
            if (!allowed) expect(got).to.equal(null);
            else if (late) expect(got).to.equal('conflict');
            else if (!confirmed && readers > 0 && title !== d.title) expect(got).to.deep.equal({ unconfirmed: [{ tile: null, parts: ['title'] }], readers });
            else {
              const versions = [...d.versions, { version: d.version, title: d.title, savedBy: d.savedBy }].slice(-KEPT_VERSIONS);
              Object.assign(d, { versions, version: d.version + 1, title, savedBy: a });
            }
            return `${title} late=${String(late)} confirmed=${String(confirmed)}`;
          },
          share: async (org, a, d, allowed) => {
            if (!d) return '-';
            const add = [person(), person()];
            const remove = pick(2) ? [person()] : [];
            const got = await repo.setShares({ orgId: org, userId: a }, d.id, d, { add: add.map(reader), remove: remove.map(reader) });
            if (!allowed) expect(got).to.equal(null);
            else {
              d.shares = d.shares.filter((s) => !remove.includes(s.id));
              for (const id of add)
                if (id !== a && !d.shares.some((s) => s.id === id)) {
                  d.shares.push({ id, by: a });
                  d.stoppedBy = null;
                }
              d.shareRevision += 1;
            }
            return `+${add.join()} -${remove.join()}`;
          },
          remove: async (org, a, d, allowed) => {
            if (!d) return '-';
            expect(await repo.remove({ orgId: org, userId: a }, d.id)).to.equal(allowed);
            if (allowed) world = world.filter((other) => other !== d);
            return '';
          },
          unshareAll: async (org, a, d) => {
            if (!d) return '-';
            const readers = d.org === org ? d.shares.filter((s) => s.id !== d.owner).length : 0;
            expect(await repo.unshareAll(org, d.id, a)).to.deep.equal(readers > 0 ? { ownerUserId: d.owner, readers } : null);
            if (readers > 0) Object.assign(d, { shares: [], shareRevision: d.shareRevision + 1, stoppedBy: a });
            return '';
          },
          handOver: async (org, a) => {
            const [heir, readBy] = [person(), pick(2) ? null : people.filter(() => pick(2) === 0)];
            const mine = world.filter((d) => d.org === org && d.owner === a);
            const readers = new Set(mine.flatMap((d) => d.shares.map((s) => s.id)).filter((id) => id !== a));
            expect((await repo.readersOf(org, a)).sort()).to.deep.equal([...readers].sort());
            const go = a === heir ? [] : mine.filter((d) => readBy === null || d.shares.some((s) => s.id !== a && readBy.includes(s.id)));
            expect(await repo.handOver(org, a, heir, readBy === null ? 'all' : { readBy })).to.equal(go.length);
            for (const d of go) pass(d, heir, [...d.handOvers, a].slice(-KEPT_HAND_OVERS));
            return `to ${heir} ${String(readBy)}`;
          },
          giveBack: async (org, a) => {
            const back = world.filter((d) => d.org === org && d.handOvers.includes(a));
            expect(await repo.giveBack(org, a)).to.equal(back.length);
            for (const d of back) pass(d, a, d.handOvers.slice(0, d.handOvers.indexOf(a)));
            return '';
          },
          erase: async (org, a) => {
            await repo.erasePerson(org, a);
            world = world.filter((d) => d.org !== org || d.owner !== a);
            for (const d of world.filter((o) => o.org === org)) {
              const named = [d.savedBy, d.stoppedBy, ...d.handOvers, ...d.versions.map((v) => v.savedBy), ...d.shares.flatMap((s) => [s.id, s.by])];
              if (!named.includes(a)) continue;
              const forget = (id: string | null): string | null => (id === a ? null : id);
              d.shareRevision += 1;
              d.savedBy = forget(d.savedBy);
              d.stoppedBy = forget(d.stoppedBy);
              d.versions = d.versions.map((v) => ({ ...v, savedBy: forget(v.savedBy) }));
              d.shares = d.shares.filter((s) => s.id !== a).map((s) => ({ ...s, by: forget(s.by) }));
              d.handOvers = d.handOvers.map(forget);
            }
            return '';
          },
        };
        // how often each comes
        const deck = ['create', 'create', 'create', 'create', 'save', 'save', 'save', 'share', 'share', 'share', 'remove', 'unshareAll', 'handOver', 'handOver', 'giveBack', pick(2) ? 'erase' : 'giveBack'];

        for (let n = 0; n < STEPS; n += 1) {
          const org = orgs[pick(5) === 0 ? 1 : 0] as string;
          const a = person();
          const mine = world.filter((d) => d.org === org && d.owner === a);
          // mostly one's own, now and then somebody else's or another organisation's
          const d = pick(4) ? one(mine) : one(world);
          const step = one(deck) as string;
          const more = await steps[step]!(org, a, d, d !== undefined && d.org === org && d.owner === a);
          said.push(`${String(n)} ${org} ${a} ${step} ${d?.id ?? ''} ${more}`);
          for (const o of orgs) {
            const want = world.filter((k) => k.org === o).map((k) => {
              const kept: Partial<Kept> & Omit<Kept, 'keyTitle'> = { ...k };
              delete kept.keyTitle;
              return kept;
            });
            expect((await fx().stored(o)).map(fromStore).sort(byId), said.join('\n')).to.deep.equal(want.sort(byId));
          }
          const viewer = { orgId: org, userId: a, principals: [reader(a)] };
          const relation = (k: Kept): 'owner' | 'reader' | null => (k.org !== org ? null : k.owner === a ? 'owner' : k.shares.some((s) => s.id === a) ? 'reader' : null);
          const may = world.filter((k) => relation(k) !== null).map((k) => k.id).sort();
          const list = await repo.list(viewer, { skip: 0, limit: 200 });
          expect([list.rows.map((r) => r._id).sort(), list.total], said.join('\n')).to.deep.equal([may, may.length]);
          const asked = one(world);
          if (asked) expect((await repo.findOpenable(viewer, asked.id))?.relation ?? null, said.join('\n')).to.equal(relation(asked));
        }
      }).timeout(180_000);
  });
}
