/**
 * The item pin repository on PostgreSQL (Alembic head, row-level security, through PgBouncer): the contract the MongoDB one meets.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { MAX_PINS } from '../../src/libs/repositories/item-pin';
import { PgItemPinRepository } from '../../src/libs/repositories/item-pin/pg';
import { describeItemPinContract } from './contract/item-pin.contract';
import { OrgLedger, PG_BINS, type PgStack, haveStack, inOrg, newId, scoped, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

const NAMES: Record<string, string> = { org_id: 'org', user_id: 'user', item_id: 'itemId', pinned_at: 'pinnedAt' };

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PgItemPinRepository (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;

    before(async () => {
      stack = await startPgStack(bin, 'item_pin_store');
    });
    after(async () => {
      await stack?.stop();
    });

    /** Until this many statements wait for a lock that somebody else holds. */
    const waiting = (n: number): Promise<void> =>
      stack.admin(async (c) => {
        for (let i = 0; ; i += 1) {
          const { rows } = await c.query("SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()");
          if (rows.length >= n) return;
          if (i > 400) throw new Error(`${String(rows.length)} of ${String(n)} waited`);
          await new Promise((r) => setTimeout(r, 25));
        }
      });

    describeItemPinContract(() => ({
      repo: scoped(new PgItemPinRepository(), new OrgLedger(), { erasePerson: 0 }),
      newId,
      columns: () =>
        stack.admin(async (c) => {
          const { rows } = await c.query<{ c: string }>("SELECT column_name AS c FROM information_schema.columns WHERE table_schema = 'dashboards' AND table_name = 'item_pins'");
          return rows.map((r) => NAMES[r.c] ?? r.c);
        }),
      stored: (orgId) =>
        stack.admin(async (c) => {
          const { rows } = await c.query<Record<string, unknown>>('SELECT * FROM dashboards.item_pins WHERE org_id = $1', [orgId]);
          return rows.map((r) => Object.fromEntries(Object.entries(r).map(([k, v]) => [NAMES[k] ?? k, v])));
        }),
    }));

    it('a place that another request takes at the same moment is no refusal: the next one is taken', async () => {
      const [orgId, userId] = [newId(), newId()];
      const seen = { hidden: [], unread: [] };
      const repo = new PgItemPinRepository();
      await stack.admin(async (c) => {
        await c.query('BEGIN');
        await c.query("INSERT INTO dashboards.item_pins (org_id, id, user_id, kind, item_id, pinned_at, place) VALUES ($1, $2, $3, 'artifact', 'theirs', now(), 1)", [orgId, newId(), userId]);
        const mine = inOrg(orgId, () => repo.pin({ orgId, userId }, { kind: 'artifact', id: 'mine' }, seen));
        await waiting(1);
        await c.query('COMMIT');
        expect(await mine).to.include({ id: 'mine' });
        const { rows } = await c.query('SELECT item_id, place FROM dashboards.item_pins WHERE org_id = $1 ORDER BY place', [orgId]);
        expect(rows).to.deep.equal([{ item_id: 'theirs', place: 1 }, { item_id: 'mine', place: 2 }]);
      });
    });

    it(`two pins and one taken off at the same moment leave no more than ${String(MAX_PINS)}`, async () => {
      const [orgId, userId] = [newId(), newId()];
      const owner = { orgId, userId };
      const repo = new PgItemPinRepository();
      const item = (id: string) => ({ kind: 'artifact' as const, id });
      const hidden = [item('hidden')];
      const pin = (id: string) => inOrg(orgId, () => repo.pin(owner, item(id), { hidden, unread: [] }));
      for (const id of ['hidden', ...Array.from({ length: MAX_PINS - 1 }, (_, i) => `open-${String(i)}`)]) await pin(id);
      await stack.admin(async (c) => {
        await c.query('BEGIN');
        // holds the first of the two at the place it has chosen
        await c.query("INSERT INTO dashboards.item_pins (org_id, id, user_id, kind, item_id, pinned_at, place) VALUES ($1, $2, $3, 'artifact', 'theirs', now(), $4)", [orgId, newId(), userId, MAX_PINS + 1]);
        const first = pin('first');
        await waiting(1);
        await inOrg(orgId, () => repo.unpin(owner, hidden));
        const second = pin('second');
        await Promise.race([second, waiting(2)]);
        await c.query('ROLLBACK');
        expect(await first).to.include({ id: 'first' });
        expect(await second).to.equal('too-many');
      });
      expect(await inOrg(orgId, () => repo.list(owner))).to.have.length(MAX_PINS);
    });

    it('a unit of work of another organisation cannot be asked for this one', async () => {
      const [mine, other, userId] = [newId(), newId(), newId()];
      const repo = new PgItemPinRepository();
      const item = { kind: 'artifact', id: 'a' } as const;
      const seen = { hidden: [], unread: [] };
      await inOrg(mine, () => repo.pin({ orgId: mine, userId }, item, seen));
      const asks: (() => Promise<unknown>)[] = [
        () => repo.pin({ orgId: mine, userId }, item, seen),
        () => repo.list({ orgId: mine, userId }),
        () => repo.unpin({ orgId: mine, userId }, [item]),
        () => repo.erasePerson(mine, userId),
      ];
      for (const ask of asks) {
        const answer = await inOrg(other, ask).then(
          () => 'answered',
          (e: Error) => e.constructor.name,
        );
        expect(answer).to.equal('InternalServerError');
      }
    });
  });
}
