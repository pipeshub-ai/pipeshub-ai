/**
 * conversation_0015 (content_rev) and conversation_0016 (memory_on) on a database that already holds conversations, as
 * an installed database is upgraded: bootstrap, migrate to head, take the conversation branch down to conversation_0014,
 * write rows as an older install holds them, then upgrade with them in place. Neither table is rewritten (the same
 * relfilenode: a metadata-only ALTER) and every existing row reads NULL, which the repository reads as revision 0 and
 * memory on (pinned by the change-rows contract).
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores   (MIGRATE_ROWS, default 2000)
 */
import 'reflect-metadata';
import { execFileSync } from 'child_process';
import { join } from 'path';
import { tmpdir } from 'os';
import { expect } from 'chai';
import { PG_BINS, haveStack } from './pg-store-harness';
import { startCluster, type Cluster } from '../libs/db/pg-harness';

const BACKEND = join(__dirname, '../../../..');
const py = (module: string, env: Record<string, string>, ...args: string[]) =>
  execFileSync(process.env.PG_TEST_MIGRATE_PYTHON!, ['-m', module, ...args], {
    cwd: BACKEND,
    stdio: 'pipe',
    env: { ...process.env, PYTHONPATH: BACKEND, PG_MIGRATE_ALLOW_DOWNGRADE: '1', ...env },
  }).toString();

(haveStack ? describe : describe.skip)('conversation_0015 and 0016 on a database that already holds conversations', function () {
  this.timeout(900000);
  let cluster: Cluster;
  before(async () => {
    cluster = await startCluster(PG_BINS[0]!, process.env.PG_TEST_WORK ?? tmpdir());
  });
  after(async () => cluster?.stop());

  it('upgrades from conversation_0014 with rows in place: no table rewrite, every existing row reads as revision 0 and memory on', async () => {
    const db = 'conv_upgrade';
    await cluster.admin((c) => c.query(`CREATE DATABASE ${db}`));
    py('db.bootstrap_roles', { PG_ADMIN_URL: `postgresql://postgres@127.0.0.1:${String(cluster.port)}/${db}`, PG_BOOTSTRAP_EXTENSIONS: 'vector,pg_trgm', PG_BOOTSTRAP_ALLOW_NO_PASSWORD: '1' });
    const url = { PG_MIGRATE_URL: `postgresql+psycopg://pipeshub_migrate@127.0.0.1:${String(cluster.port)}/${db}` };
    py('db.migrate', url);
    py('db.migrate', url, 'downgrade', 'conversation_0014');
    const N = Number(process.env.MIGRATE_ROWS || 2000);
    // The upgrade is only shown on a table that holds messages.
    if (!Number.isInteger(N) || N < 1) throw new Error(`MIGRATE_ROWS must be a positive integer, got '${String(process.env.MIGRATE_ROWS)}'`);
    const org = 'a'.repeat(24), sid = 'b'.repeat(24), user = 'c'.repeat(24);
    await cluster.admin(async (c) => {
      const cols = (await c.query(`SELECT column_name FROM information_schema.columns WHERE table_schema='conversation' AND table_name IN ('chat_messages','chat_sessions') AND column_name IN ('content_rev','memory_on')`)).rows;
      expect(cols, 'columns gone at 0014').to.deep.equal([]);
      await c.query(`INSERT INTO conversation.chat_sessions (org_id, id, session_type, user_id, initiator, title, last_activity_at, status, created_at, updated_at)
                     VALUES ($1, $2, 'chat', $3, $3, 't', now(), 'Complete', now(), now())`, [org, sid, user]);
      await c.query(`INSERT INTO conversation.chat_messages (org_id, id, session_id, seq, message_type, content, created_at, updated_at)
                     SELECT $1, lpad(to_hex(g), 24, '0'), $2, g, 'bot_response', 'x', now(), now() FROM generate_series(1, $3::int) g`, [org, sid, N]);
    }, db);
    const node = async () => cluster.admin(async (c) => (await c.query(`SELECT pg_relation_filenode('conversation.chat_messages') AS m, pg_relation_filenode('conversation.chat_sessions') AS s`)).rows[0], db);
    const before = await node();
    const t0 = Date.now();
    py('db.migrate', url);
    const ms = Date.now() - t0;
    const after = await node();
    const counts = await cluster.admin(async (c) => (await c.query(
      `SELECT (SELECT count(*) FROM conversation.chat_messages WHERE content_rev IS NULL) AS m, (SELECT count(*) FROM conversation.chat_sessions WHERE memory_on IS NULL) AS s`)).rows[0], db);
    console.log(`conversation_0015/0016 N=${String(N)} upgrade (whole runner incl. checks) ${String(ms)} ms; relfilenode messages ${String(before.m)}->${String(after.m)} sessions ${String(before.s)}->${String(after.s)}; NULL content_rev ${String(counts.m)}, NULL memory_on ${String(counts.s)}`);
    expect(after).to.deep.equal(before);
    expect(Number(counts.m)).to.equal(N);
    expect(Number(counts.s)).to.equal(1);
  });
});
