/**
 * Every two changes of one dashboard at once, against the same two one after the other in both orders: what is stored, what each
 * was told and what each person may open afterwards is what one of the orders gives. DASHBOARD_PAIR_ROUNDS asks for more.
 */
import { expect } from 'chai';
import type { DashboardPerson, DashboardRepository } from '../../../src/libs/repositories/dashboard';
import { definition, tile, type DashboardFixture } from './dashboard.contract';

const ROUNDS = Number(process.env.DASHBOARD_PAIR_ROUNDS ?? 1);
/** How many ms one of the two starts before the other, round by round. */
const LEADS = [0, 0, 1, 1, 3, 3];
const PEOPLE = ['ada', 'bob', 'eve', 'cyd', 'admin'] as const;
type Cast = Record<(typeof PEOPLE)[number] | 'org', string>;
interface Seen {
  version: number;
  shareRevision: number;
}
type Change = (repo: DashboardRepository, c: Cast, id: string, seen: Seen) => Promise<unknown>;

const person = (c: Cast, userId = c.ada): DashboardPerson => ({ orgId: c.org, userId });
const user = (id: string) => ({ type: 'user' as const, id });
const wait = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));
/** A step takes so many at a time: until none is left. */
const untilNone = async (step: () => Promise<number>): Promise<number> => {
  let sum = 0;
  for (let n = await step(); n > 0; n = await step()) sum += n;
  return sum;
};

const CHANGES: Record<string, Change> = {
  'share with Bob': (r, c, id, seen) => r.setShares(person(c), id, seen, { add: [user(c.bob)] }),
  'share with Eve': (r, c, id, seen) => r.setShares(person(c), id, seen, { add: [user(c.eve)] }),
  'unshare from Bob': (r, c, id, seen) => r.setShares(person(c), id, seen, { remove: [user(c.bob)] }),
  'save new words, confirmed': (r, c, id, seen) => r.saveVersion(person(c), id, seen, definition('new words', [tile('Open', 't1')]), true),
  'save new words': (r, c, id, seen) => r.saveVersion(person(c), id, seen, definition('new words', [tile('Open', 't1')])),
  'save the same words': (r, c, id, seen) => r.saveVersion(person(c), id, seen, { ...definition('agreed', [tile('Open', 't1')]), refreshSeconds: 600 } as never),
  'stop the sharing': (r, c, id) => r.unshareAll(c.org, id, c.admin),
  'hand over to Bob': (r, c) => untilNone(() => r.handOver(c.org, c.ada, c.bob, 'all')),
  'give back to Cyd': (r, c) => untilNone(() => r.giveBack(c.org, c.cyd)),
  'erase Bob': (r, c) => r.erasePerson(c.org, c.bob),
  'erase Ada': (r, c) => r.erasePerson(c.org, c.ada),
  'forget Cyd': (r, c) => r.forgetPerson(c.org, c.cyd),
  delete: (r, c, id) => r.remove(person(c), id),
};
const READERS: Record<string, (typeof PEOPLE)[number][]> = { 'not shared': [], 'read by Bob': ['bob'], 'read by Bob and Eve': ['bob', 'eve'] };

export function describeDashboardPairs(fx: () => DashboardFixture): void {
  describe('two changes of one dashboard at once', () => {
    /** Cyd made it and has left; Ada has it since, so that it can go back. */
    const start = async (readers: (typeof PEOPLE)[number][]): Promise<{ c: Cast; id: string; seen: Seen }> => {
      const { repo, newId } = fx();
      const c = Object.fromEntries(['org', ...PEOPLE].map((name) => [name, newId()])) as Cast;
      let now = await repo.create({ owner: person(c, c.cyd), definition: definition('agreed', [tile('Open')]) });
      if (typeof now === 'string') throw new Error(now);
      const id = now._id;
      await repo.handOver(c.org, c.cyd, c.ada, 'all');
      if (readers.length > 0) {
        const shared = await repo.setShares(person(c), id, now, { add: readers.map((name) => user(c[name])) });
        if (shared === null || typeof shared === 'string') throw new Error(String(shared));
        now = shared;
      }
      return { c, id, seen: { version: now.version, shareRevision: now.shareRevision } };
    };

    /** The store, the answers and what each person may open, with everybody by their name and no moments. */
    const after = async (c: Cast, id: string, told: unknown[]): Promise<string> => {
      const { repo, stored } = fx();
      const may: Record<string, unknown> = {};
      for (const name of PEOPLE) {
        const viewer = { ...person(c, c[name]), principals: [user(c[name])] };
        const got = await repo.findOpenable(viewer, id);
        const { total, rows } = await repo.list(viewer, { skip: 0, limit: 10 });
        may[name] = [got?.relation ?? null, got?.dashboard.definition?.data.title ?? null, total, rows.map((row) => row.title)];
      }
      let text = JSON.stringify([await stored(c.org), told, may], (key, value: unknown) =>
        (/(^at|At|Since)$/.test(key) || key === 'definitionBytes') && value !== null ? 'then' : value,
      );
      for (const [name, theirs] of Object.entries(c)) text = text.replaceAll(theirs, name);
      return text.replaceAll(id, 'it');
    };

    for (const [name, readers] of Object.entries(READERS))
      it(`${name}: like one after the other`, async () => {
        const names = Object.keys(CHANGES);
        const run = (which: string, w: { c: Cast; id: string; seen: Seen }): Promise<unknown> => CHANGES[which]!(fx().repo, w.c, w.id, w.seen);
        const inTurn = async (one: string, two: string): Promise<[Cast, string, unknown, unknown]> => {
          const w = await start(readers);
          return [w.c, w.id, await run(one, w), await run(two, w)];
        };
        const wrong: string[] = [];
        for (const [i, a] of names.entries())
          for (const b of names.slice(i)) {
            const [c1, id1, a1, b1] = await inTurn(a, b);
            const [c2, id2, b2, a2] = await inTurn(b, a);
            const orders = [await after(c1, id1, [a1, b1]), await after(c2, id2, [a2, b2])];
            for (let n = 0; n < ROUNDS; n += 1) {
              const w = await start(readers);
              const lead = LEADS[n % LEADS.length]!;
              const told = await Promise.all([wait(n % 2 ? lead : 0).then(() => run(a, w)), wait(n % 2 ? 0 : lead).then(() => run(b, w))]);
              const got = await after(w.c, w.id, told);
              if (!orders.includes(got)) wrong.push(`${a} beside ${b}\n  at once ${got}\n  first   ${orders[0]!}\n  second  ${orders[1]!}`);
            }
          }
        expect(wrong, wrong.slice(0, 4).join('\n\n')).to.have.length(0);
      }).timeout(120_000 + 120_000 * ROUNDS);
  });
}
