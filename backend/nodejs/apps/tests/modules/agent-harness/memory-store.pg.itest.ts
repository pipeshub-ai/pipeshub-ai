/**
 * P7.3 governed memory on PostgreSQL (Alembic head, row-level security, PgBouncer in transaction mode): the memory
 * store contract (MS-1..MS-6), governed memory through admission, claim, the run's end and erasure with the PostgreSQL
 * store under the in-memory collaborators, and the PostgreSQL cases: a racing proposal keeps one memory and answers the
 * first, a guarded status change moves once, the sweep reads every org's unsettled runs, another org sees nothing.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { Client } from 'pg';
import sinon from 'sinon';
import { PgMemoryStore, citingQuery } from '../../../src/libs/repositories/agent-harness/memory/pg';
import { crossOrgUnit } from '../../../src/libs/repositories/agent-harness/pg-documents/ambient';
import { inMemoryCollaborators } from './support/in-memory-collaborators';
import { describeMemoryAdmissionContract } from './support/memory-admission-contract';
import {
  describeMemoryStoreContract,
  memoryFixture,
} from './support/memory-store-contract';
import {
  PgStack,
  hexOrg,
  inOrg,
  pgBins,
  pgSuite,
  resetHarnessPg,
  scopedStore,
  startHarnessPg,
} from './support/harness-pg';

const ORG_ARGS = {
  get: 0,
  byIds: 0,
  citing: 0,
  list: 0,
  update: 0,
  delete: 0,
  eraseSession: 0,
  eraseUser: 0,
  eraseOrg: 0,
  eraseAgent: 0,
};

for (const bin of pgBins()) {
  pgSuite(
    `agent harness governed memory on PostgreSQL (${bin}) behind PgBouncer`,
    function () {
      this.timeout(120_000);
      let stack: PgStack;
      before(async () => {
        stack = await startHarnessPg(bin, 'harness_memory');
      });
      after(async () => {
        await stack?.stop();
      });

      const fresh = async () => {
        await resetHarnessPg(stack);
        return scopedStore(new PgMemoryStore(), ORG_ARGS);
      };

      describeMemoryStoreContract('postgres', fresh, () => {
        const query = Client.prototype.query as (...args: unknown[]) => unknown;
        const stub = sinon.stub(Client.prototype, 'query').callsFake(function (
          this: Client,
          ...args: unknown[]
        ) {
          const text =
            typeof args[0] === 'string'
              ? args[0]
              : (args[0] as { text?: string }).text;
          return text?.includes('memories_move_replaced') === true
            ? Promise.reject(new Error('retiring failed'))
            : query.apply(this, args);
        } as never);
        return () => stub.restore();
      });
      describeMemoryAdmissionContract(
        'postgres memory, in-memory collaborators',
        inMemoryCollaborators,
        fresh,
      );

      describe('PostgreSQL memory invariants', () => {
        beforeEach(() => resetHarnessPg(stack));

        it('racing proposals of one id keep one memory, and every answer is the first one stored', async () => {
          const orgId = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          const base = memoryFixture({ orgId, status: 'pending', label: null });
          const answers = await Promise.all(
            Array.from({ length: 8 }, (_, i) =>
              store.propose({ ...base, content: `take ${String(i)}` }),
            ),
          );
          expect(answers.filter((answer) => answer.created)).to.have.length(1);
          const first = answers.find((answer) => answer.created)!.memory;
          for (const answer of answers)
            expect(answer.memory).to.deep.equal(first);
          const rows = await stack.admin((c) =>
            c.query(`SELECT count(*)::int AS n FROM harness.memories`),
          );
          expect(rows.rows[0].n).to.equal(1);
        });

        it('a guarded status change moves once under racing reviewers', async () => {
          const orgId = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          const entry = memoryFixture({ orgId, status: 'proposed' });
          await store.propose(entry);
          const moved = await Promise.all(
            Array.from({ length: 6 }, (_, i) =>
              store.update(
                orgId,
                entry.memoryId,
                {
                  status: 'accepted',
                  reviewedBy: `r${String(i)}`,
                  updatedAt: 9,
                },
                'proposed',
              ),
            ),
          );
          expect(moved.filter((m) => m !== null)).to.have.length(1);
        });

        it("the sweep reads every org's unsettled runs as the jobs role, oldest first", async () => {
          const a = hexOrg();
          const b = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          await store.propose(
            memoryFixture({
              orgId: a,
              runId: 'run-a',
              status: 'pending',
              createdAt: 20,
            }),
          );
          await store.propose(
            memoryFixture({
              orgId: b,
              runId: 'run-b',
              status: 'pending',
              createdAt: 10,
            }),
          );
          await store.propose(
            memoryFixture({
              orgId: b,
              runId: 'run-b',
              status: 'pending',
              createdAt: 30,
            }),
          );
          await store.propose(
            memoryFixture({
              orgId: a,
              runId: 'run-c',
              status: 'accepted',
              createdAt: 5,
            }),
          );
          expect(await new PgMemoryStore().pendingRuns(100, 10)).to.deep.equal([
            { orgId: b, runId: 'run-b' },
            { orgId: a, runId: 'run-a' },
          ]);
          expect(await new PgMemoryStore().pendingRuns(15, 10)).to.deep.equal([
            { orgId: b, runId: 'run-b' },
          ]);
        });

        it('another organisation bound to the unit reads and erases nothing of this one', async () => {
          const mine = hexOrg();
          const theirs = hexOrg();
          const raw = new PgMemoryStore();
          const entry = memoryFixture({ orgId: mine });
          await inOrg(mine, () => raw.propose(entry));
          expect(
            await inOrg(theirs, () =>
              raw.get(mine, entry.memoryId).catch((e: Error) => e),
            ),
          ).to.be.instanceOf(Error);
          expect(
            await inOrg(theirs, () =>
              raw.eraseOrg(mine).catch((e: Error) => e),
            ),
          ).to.be.instanceOf(Error);
          expect(
            await inOrg(theirs, () => raw.list(theirs, { limit: 10 })),
          ).to.deep.equal([]);
          expect(
            await inOrg(mine, () => raw.get(mine, entry.memoryId)),
          ).to.deep.equal(entry);
        });

        it('an erasure takes the superseded chain in one unit', async () => {
          const orgId = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          const latest = memoryFixture({ orgId, sessionId: 'ses-x' });
          const middle = memoryFixture({
            orgId,
            sessionId: 'ses-y',
            supersededBy: latest.memoryId,
          });
          const oldest = memoryFixture({
            orgId,
            sessionId: 'ses-z',
            supersededBy: middle.memoryId,
          });
          for (const entry of [latest, middle, oldest])
            await store.propose(entry);
          expect(await store.eraseSession(orgId, 'ses-x')).to.equal(3);
          expect(await store.list(orgId, { limit: 10 })).to.deep.equal([]);
        });
      });

      describe("CIT-2: memory's reverse index of cited records (QA-CIT2-1, QA-CIT2-6)", () => {
        beforeEach(() => resetHarnessPg(stack));
        const cited = (orgId: string, memoryId: string, ...records: string[]) =>
          memoryFixture({ orgId, memoryId, citations: records.map((recordId, i) => ({ citationId: `${memoryId}-${i}`, recordId })) });
        const sideRows = (orgId: string) =>
          stack.admin(async (c) =>
            (await c.query<{ record_id: string; memory_id: string }>(
              'SELECT record_id, memory_id FROM harness.memory_cited_records WHERE org_id = $1 ORDER BY record_id, memory_id', [orgId])).rows);

        it('the index follows the memory: written with it, gone with it by every erasure', async () => {
          const orgId = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          await store.propose(cited(orgId, 'm1', 'rec-a', 'rec-b', 'rec-a'));
          await store.propose(memoryFixture({ orgId, memoryId: 'm2' }));
          expect(await sideRows(orgId)).to.deep.equal([{ record_id: 'rec-a', memory_id: 'm1' }, { record_id: 'rec-b', memory_id: 'm1' }]);
          await store.propose(cited(orgId, 'm3', 'rec-b'));
          await store.propose({ ...cited(orgId, 'm1', 'rec-z'), content: 'a repeat proposal of m1 changes nothing' });
          expect((await store.citing(orgId, 'rec-b', { limit: 10 })).map((m) => m.memoryId)).to.deep.equal(['m1', 'm3']);
          expect(await store.delete(orgId, 'm1')).to.equal(true);
          expect(await sideRows(orgId)).to.deep.equal([{ record_id: 'rec-b', memory_id: 'm3' }]);
          expect(await store.eraseOrg(orgId)).to.be.greaterThan(0);
          expect(await sideRows(orgId)).to.deep.equal([]);
        });

        it("the index rows are written in the memory's unit: when they fail, the memory is not stored either (QA r2-4)", async () => {
          const orgId = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          await stack.admin((c) => c.query(`CREATE FUNCTION harness.test_refuse() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RAISE EXCEPTION 'index write refused'; END$$;
            CREATE TRIGGER test_refuse BEFORE INSERT ON harness.memory_cited_records FOR EACH ROW EXECUTE FUNCTION harness.test_refuse()`));
          try {
            const outcome = await store.propose(cited(orgId, 'm1', 'rec-a')).then(() => 'stored', (e: Error) => e.message);
            expect(outcome).to.match(/index write refused/);
            expect(await store.get(orgId, 'm1')).to.equal(null);
            // a memory with no citation writes no index row
            expect((await store.propose(memoryFixture({ orgId, memoryId: 'm2' }))).created).to.equal(true);
          } finally {
            await stack.admin((c) => c.query('DROP TRIGGER test_refuse ON harness.memory_cited_records; DROP FUNCTION harness.test_refuse()'));
          }
        });

        it("a read from a jobs unit (the role whose policy spans orgs) still answers only the org's memories", async () => {
          const a = hexOrg();
          const b = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          await store.propose(cited(a, 'ma', 'rec-shared'));
          await store.propose(cited(b, 'mb', 'rec-shared'));
          const seen = await crossOrgUnit('test', { write: false }, () => new PgMemoryStore().citing(a, 'rec-shared', { limit: 10 }));
          expect(seen.map((m) => m.memoryId)).to.deep.equal(['ma']);
        });

        it('run as the node role under row security, the read is an index lookup on the record, not a walk of cited memories', async () => {
          const org = hexOrg();
          const store = scopedStore(new PgMemoryStore(), ORG_ARGS);
          await store.propose(cited(org, 'seed', 'rec-hot'));
          // 20 000 cited memories in this org and another: 1 in 200 citing rec-hot, 1 in 10 of the rest rec-warm
          for (const target of [org, hexOrg()])
            await stack.admin((c) => c.query(
              `INSERT INTO harness.memories (org_id, memory_id, doc, region)
               SELECT $1, 'g' || g, jsonb_set(jsonb_set(m.doc, '{memoryId}', to_jsonb('g' || g)), '{citations}',
                 jsonb_build_array(jsonb_build_object('citationId', 'c' || g, 'recordId', CASE WHEN g % 200 = 0 THEN 'rec-hot' WHEN g % 10 = 0 THEN 'rec-warm' ELSE 'rec-' || g END))), m.region
               FROM harness.memories m, generate_series(1, 10000) g WHERE m.memory_id = 'seed'`, [target]));
          // the index rows the store writes with each memory
          await stack.admin((c) => c.query(
            `INSERT INTO harness.memory_cited_records (org_id, record_id, memory_id, region)
             SELECT m.org_id, m.doc->'citations'->0->>'recordId', m.memory_id, m.region FROM harness.memories m WHERE m.memory_id LIKE 'g%'`));
          await stack.admin((c) => c.query('ANALYZE harness.memories; ANALYZE harness.memory_cited_records'));
          // the store's own statement, as the node role runs it
          const explain = (sql: string, params: unknown[]): Promise<string> =>
            stack.admin(async (c) => {
              await c.query('BEGIN');
              try {
                await c.query('SET LOCAL ROLE pipeshub_node');
                await c.query(`SELECT set_config('app.org_id', $1, true)`, [org]);
                const { rows } = await c.query<{ 'QUERY PLAN': string }>(`EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) ${sql}`, params);
                return rows.map((r) => r['QUERY PLAN']).join('\n');
              } finally {
                await c.query('ROLLBACK');
              }
            });
          const plan = await explain(citingQuery(false), [org, 'rec-hot', 500]);
          // an index or bitmap index scan of the btree, with the record in its index condition
          expect(plan, plan).to.match(/(Index (Only )?Scan using|Bitmap Index Scan on) memory_cited_records_pkey[^\n]*\n\s+Index Cond: [^\n]*record_id/);
          expect(plan, plan).to.not.match(/Rows Removed by Filter: [1-9]\d{2,}/);
          expect(await store.citing(org, 'rec-hot', { limit: 500 })).to.have.length(51);

          // a page from a cursor in the middle reads about a page of index rows, not every row after the cursor (QA r2-1)
          const hot = await stack.admin(async (c) => (await c.query<{ memory_id: string }>(
            "SELECT memory_id FROM harness.memory_cited_records WHERE org_id = $1 AND record_id = 'rec-warm' ORDER BY memory_id", [org])).rows.map((r) => r.memory_id));
          expect(hot).to.have.length(950);
          const cursor = hot[400]!;
          const paged = await explain(citingQuery(true), [org, 'rec-warm', 20, cursor]);
          const scanned = /(?:Index (?:Only )?Scan using|Bitmap Heap Scan on|Bitmap Index Scan on) memory_cited_records(?:_pkey)?[^\n]*actual rows=(\d+)/.exec(paged);
          expect(scanned, paged).to.not.equal(null);
          expect(Number(scanned![1]), paged).to.be.at.most(40);
          expect(paged, paged).to.match(/Index Cond: [^\n]*record_id[^\n]*memory_id > /);
          const page = await store.citing(org, 'rec-warm', { limit: 20, after: cursor });
          expect(page.map((m) => m.memoryId)).to.deep.equal(hot.slice(401, 421));
        });
      });
    },
  );
}
