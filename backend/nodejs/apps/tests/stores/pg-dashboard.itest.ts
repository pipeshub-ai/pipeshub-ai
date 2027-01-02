/**
 * The dashboard repository on PostgreSQL (Alembic head, row-level security, through PgBouncer): the contract the MongoDB one meets.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgUnitOfWork } from '../../src/libs/repositories/pg';
import type {
  DashboardDto,
  Unconfirmed,
} from '../../src/libs/repositories/dashboard';
import { PgDashboardRepository } from '../../src/libs/repositories/dashboard/pg';
import { getUserRepository } from '../../src/libs/repositories/user';
import {
  definition,
  describeDashboardContract,
  type DashboardFixture,
} from './contract/dashboard.contract';
import { describeDashboardModel } from './contract/dashboard.model';
import { describeDashboardLives } from './contract/dashboard-lives.contract';
import { describeDashboardPairs } from './contract/dashboard-pairs.contract';
import {
  describeDashboardLeaving,
  type LeavingFixture,
} from './contract/dashboard-leaving.contract';
import {
  describeDashboardSharing,
  describeSharingWithPeople,
} from '../ee/modules/dashboard-sharing/dashboard-sharing.contract';
import { IdentityWorld } from './pg-identity-harness';
import {
  OrgLedger,
  PG_BINS,
  type PgStack,
  haveStack,
  inOrg,
  newId,
  scoped,
  startPgStack,
} from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

type Row = Record<string, unknown>;

const TABLES: Record<string, string> = {
  dashboards: '',
  dashboard_versions: 'versions.',
  dashboard_shares: 'shares.',
  dashboard_hand_overs: 'handOvers.',
};
/** The columns that tie the rows of one dashboard together; everything else is a column of the contract. */
const TIES = new Set(['org_id', 'dashboard_id', 'pos']);
const camel = (column: string): string =>
  column.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase());
const named = (table: string, column: string): string =>
  table === 'dashboards'
    ? ({ org_id: 'org', owner_user_id: 'owner' }[column] ?? camel(column))
    : `${TABLES[table] ?? `${table}.`}${camel(column)}`;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PgDashboardRepository (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    let docStore: string | undefined;
    const world = new IdentityWorld(undefined as never, new OrgLedger());
    const repo = scoped(new PgDashboardRepository(), new OrgLedger(), {
      unshareAll: 0,
      takeBackShare: 0,
      listShared: 0,
      readersOf: 0,
      handOver: 0,
      giveBack: 0,
      forgetPerson: 0,
      erasePerson: 0,
    });

    before(async () => {
      docStore = process.env.DOC_STORE;
      stack = await startPgStack(bin, 'dashboard_store');
      world.stack = stack;
      process.env.DOC_STORE = 'postgres';
    });
    after(async () => {
      if (docStore === undefined) delete process.env.DOC_STORE;
      else process.env.DOC_STORE = docStore;
      await stack?.stop();
    });

    const received = (): number =>
      (
        stack.pool as unknown as {
          _clients: { connection: { stream: { bytesRead: number } } }[];
        }
      )._clients.reduce((n, c) => n + c.connection.stream.bytesRead, 0);

    /** Until a statement on a dashboard waits for a lock that somebody else holds. */
    const somebodyWaits = (behind: string): Promise<void> =>
      stack.admin(async (c) => {
        for (let i = 0; ; i += 1) {
          const { rows } = await c.query(
            "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%dashboards%'",
          );
          if (rows.length > 0) return;
          if (i > 400) throw new Error(`${behind}: nobody waited`);
          await new Promise((r) => setTimeout(r, 25));
        }
      });

    const stored = (orgId: string): Promise<Row[]> =>
      stack.admin(async (c) => {
        const all = new Map<unknown, Row>();
        for (const [table, prefix] of Object.entries(TABLES)) {
          const order =
            table === 'dashboards'
              ? 'id'
              : table === 'dashboard_versions'
                ? 'dashboard_id, version'
                : 'dashboard_id, pos';
          const { rows } = await c.query<Row>(
            `SELECT * FROM dashboards.${table} WHERE org_id = $1 ORDER BY ${order}`,
            [orgId],
          );
          const list = prefix.slice(0, -1);
          for (const row of rows) {
            if (!list)
              all.set(
                row.id,
                Object.fromEntries(
                  Object.entries(row).map(([k, v]) => [named(table, k), v]),
                ),
              );
            else {
              const parent = all.get(row.dashboard_id);
              if (!parent)
                throw new Error(`a row of ${table} without its dashboard`);
              const kept = Object.entries(row).filter(([k]) => !TIES.has(k));
              ((parent[list] ??= []) as Row[]).push(
                Object.fromEntries(kept.map(([k, v]) => [camel(k), v])),
              );
            }
          }
        }
        return [...all.values()];
      });

    const people = (): LeavingFixture => ({
      rsAvailable: false,
      newOrg: () => world.newOrg(),
      account: async (orgId, role) => {
        if (role === 'admin') return world.adminOf(orgId);
        const fields = {
          email: `person-${newId()}@example.com`,
          fullName: 'Person',
          role,
        };
        return (
          await inOrg(orgId, () => getUserRepository().create(orgId, fields))
        )._id;
      },
      setRole: (orgId, userId, role) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query(
            'UPDATE identity.users SET role = $3 WHERE org_id = $1 AND id = $2',
            [orgId, userId, role],
          );
          expect(rowCount).to.equal(1);
        }),
      become: (orgId, userId, state) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query(
            `UPDATE identity.users SET ${state === 'disabled' ? 'is_disabled = true' : "kind = 'service'"} WHERE org_id = $1 AND id = $2`,
            [orgId, userId],
          );
          expect(rowCount).to.equal(1);
        }),
      as: async (orgId, fn) => inOrg(orgId, fn, await world.adminOf(orgId)),
      stored,
    });
    describeDashboardLeaving(people);
    describeSharingWithPeople(people, 'everywhere');
    describeDashboardLives(people);

    const fixture = (): DashboardFixture => ({
      repo,
      newId,
      // pins have a repository and a contract of their own: pg-item-pin.itest.ts
      columns: () =>
        stack.admin(async (c) => {
          const { rows } = await c.query<{ t: string; c: string }>(
            "SELECT table_name AS t, column_name AS c FROM information_schema.columns WHERE table_schema = 'dashboards' AND table_name <> 'item_pins'",
          );
          return rows
            .filter((r) => r.t === 'dashboards' || !TIES.has(r.c))
            .map((r) => named(r.t, r.c));
        }),
      stored,
      bytesRead: async (fn) => {
        const before = received();
        await fn();
        return received() - before;
      },
      overwriteDefinition: (orgId, id, value) =>
        stack.admin(async (c) => {
          const { rowCount } = await c.query(
            'UPDATE dashboards.dashboards SET definition = $3::jsonb WHERE org_id = $1 AND id = $2',
            [orgId, id, JSON.stringify(value)],
          );
          expect(rowCount).to.equal(1);
        }),
      // the server ends the session when its unit of work begins a second write
      dieAfterFirstWrite: async (fn) => {
        await stack.admin(async (c) => {
          await c.query(`CREATE FUNCTION public.end_at_second_write() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $f$
            BEGIN
              IF COALESCE(NULLIF(current_setting('test.writes', true), ''), '0') <> '0' THEN PERFORM pg_terminate_backend(pg_backend_pid()); END IF;
              PERFORM set_config('test.writes', '1', true);
              RETURN NULL;
            END $f$`);
          for (const table of Object.keys(TABLES))
            await c.query(
              `CREATE TRIGGER end_at_second_write BEFORE INSERT OR UPDATE OR DELETE ON dashboards.${table} FOR EACH STATEMENT EXECUTE FUNCTION public.end_at_second_write()`,
            );
        });
        try {
          const outcome = await fn().then(
            () => 'finished',
            () => 'ended',
          );
          expect(outcome).to.equal('ended');
        } finally {
          await stack.admin((c) =>
            c.query('DROP FUNCTION public.end_at_second_write() CASCADE'),
          );
        }
      },
    });
    describeDashboardContract(fixture);
    describeDashboardModel(fixture);
    describeDashboardSharing(fixture);
    describeDashboardPairs(fixture);

    it('an erase that waited for a change of the dashboard also finds what the change wrote', async () => {
      const real = new PgDashboardRepository();
      const [orgId, a, h, e] = [newId(), newId(), newId(), newId()];
      const [was, owner] = [
        { orgId, userId: a },
        { orgId, userId: h },
      ];
      const kept = (
        d: DashboardDto | Unconfirmed | string | null,
      ): DashboardDto => {
        if (d === null || typeof d === 'string' || 'unconfirmed' in d)
          throw new Error(JSON.stringify(d));
        return d;
      };
      // `a` had it for a while: once it is given back, only what they saved names them.
      const one = (): Promise<DashboardDto> =>
        inOrg(orgId, async () => {
          const d = kept(
            await real.create({ owner, definition: definition('x') }),
          );
          await real.handOver(orgId, h, a, 'all');
          const saved = kept(
            await real.saveVersion(was, d._id, d, definition('y')),
          );
          await real.giveBack(orgId, h);
          return saved;
        });
      const save = async (d: DashboardDto): Promise<DashboardDto> =>
        kept(await real.saveVersion(owner, d._id, d, definition('z')));
      const changes: Record<string, (d: DashboardDto) => Promise<unknown>> = {
        'a save': save,
        'two saves': async (d) => save(await save(d)),
        'a change of readers': (d) =>
          real.setShares(owner, d._id, d, { add: [{ type: 'user', id: e }] }),
        'a hand-over': () => real.handOver(orgId, h, e, 'all'),
      };
      for (const [name, change] of Object.entries(changes)) {
        const d = await one();
        let release = (): void => undefined;
        const held = new Promise<void>((resolve) => (release = resolve));
        let changed = (): void => undefined;
        const done = new Promise<void>((resolve) => (changed = resolve));
        const changing = inOrg(orgId, () =>
          new PgUnitOfWork().run(async () => {
            await change(d);
            changed();
            await held;
          }),
        );
        await done;
        const erasing = inOrg(orgId, () => real.erasePerson(orgId, a));
        try {
          await somebodyWaits(name);
        } finally {
          release();
        }
        await Promise.all([changing, erasing]);
        expect(JSON.stringify(await stored(orgId)), name).to.not.contain(a);
        await inOrg(orgId, () => real.erasePerson(orgId, h));
        await inOrg(orgId, () => real.erasePerson(orgId, e));
      }
    });

    it('a dashboard deleted after the purge has looked and before it holds it is not counted', async () => {
      const real = new PgDashboardRepository();
      const [orgId, a, h] = [newId(), newId(), newId()];
      const owner = { orgId, userId: h };
      const shared = (): Promise<DashboardDto> =>
        inOrg(orgId, async () => {
          const d = await real.create({ owner, definition: definition('x') });
          if (typeof d === 'string') throw new Error(d);
          await real.setShares(owner, d._id, d, {
            add: [{ type: 'user', id: a }],
          });
          return d;
        });
      const [gone, left] = [await shared(), await shared()];
      let release = (): void => undefined;
      const held = new Promise<void>((resolve) => (release = resolve));
      let deleted = (): void => undefined;
      const done = new Promise<void>((resolve) => (deleted = resolve));
      const deleting = inOrg(orgId, () =>
        new PgUnitOfWork().run(async () => {
          expect(await real.remove(owner, gone._id)).to.equal(true);
          deleted();
          await held;
        }),
      );
      await done;
      const forgetting = inOrg(orgId, () => real.forgetPerson(orgId, a));
      try {
        await somebodyWaits('a delete');
      } finally {
        release();
      }
      const [count] = await Promise.all([forgetting, deleting]);
      expect(count).to.equal(1);
      const after = JSON.stringify(await stored(orgId));
      expect(after).to.contain(left._id).and.not.contain(gone._id);
      expect(after).to.not.contain(a);
    });

    it('another kind of reader can be stored without a new revision; an account is still named by its id', async () => {
      const [orgId, userId] = [newId(), newId()];
      const made = await inOrg(orgId, () =>
        new PgDashboardRepository().create({
          owner: { orgId, userId },
          definition: definition('x'),
        }),
      );
      if (typeof made === 'string') throw new Error(made);
      const add = (type: string, id: string): Promise<string> =>
        stack.admin((c) =>
          c
            .query(
              `INSERT INTO dashboards.dashboard_shares (org_id, dashboard_id, principal_type, principal_id, shared_at, pos)
                 VALUES ($1, $2, $3, $4, now(), 1)`,
              [orgId, made._id, type, id],
            )
            .then(
              () => 'stored',
              (e: { code?: string }) => String(e.code),
            ),
        );
      expect(await add('circle', 'any-form:1')).to.equal('stored');
      expect(await add('user', 'any-form:1')).to.equal('23514');
      expect(await add('user', newId())).to.equal('stored');
    });

    it('a unit of work of another organisation cannot be asked for this one', async () => {
      const [mine, other, userId] = [newId(), newId(), newId()];
      const real = new PgDashboardRepository();
      const made = await inOrg(mine, () =>
        real.create({
          owner: { orgId: mine, userId },
          definition: definition('x'),
        }),
      );
      if (typeof made === 'string') throw new Error(made);
      const asks: (() => Promise<unknown>)[] = [
        () => real.findOpenable({ orgId: mine, userId }, made._id),
        () => real.list({ orgId: mine, userId }, { skip: 0, limit: 1 }),
        () => real.erasePerson(mine, userId),
        () => real.handOver(mine, userId, newId(), 'all'),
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
