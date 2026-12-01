import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention } from '../../../src/libs/janitor/data-retention';
import { TtlSweeper } from '../../../src/libs/services/ttl-sweeper.service';

describe('TtlSweeper targets', () => {
  const HOUR = 3600_000;
  const now = new Date('2026-06-15T12:00:00Z');
  let calls: Array<{ sql: string; params: unknown[] }>;
  let answer: (sql: string, call: number) => number | Error;

  const tableOf = (sql: string): string =>
    /DELETE FROM ([a-z_]+\.[a-z_]+)/.exec(sql)?.[1] ?? 'other';

  beforeEach(() => {
    calls = [];
    answer = () => 0;
    const unit = async (fn: unknown) => {
      const k = {
        query: async (sql: string, params: unknown[] = []) => {
          calls.push({ sql, params });
          const n = answer(sql, calls.filter((c) => c.sql === sql).length);
          if (n instanceof Error) throw n;
          return { rows: [], rowCount: n };
        },
      };
      return (fn as (k: unknown) => Promise<unknown>)(k);
    };
    const proto = TtlSweeper.prototype as unknown as { inJobs: unknown; inOrg: unknown; orgIds: unknown };
    sinon.stub(proto, 'inJobs').callsFake(unit);
    sinon.stub(proto, 'inOrg').callsFake((_org: unknown, fn: unknown) => unit(fn));
    sinon.stub(proto, 'orgIds').resolves(['o1']);
  });
  afterEach(() => sinon.restore());

  const sweeper = (): TtlSweeper =>
    new TtlSweeper({ info: sinon.stub(), error: sinon.stub() } as never, 60_000, () => now);
  // the targets nothing removed before belong to the retentionSweep task, which runs one batch each
  const retentionBatch = async () =>
    (await sweeper().sweepBatch(undefined, { retentionTargets: true })).removed;

  it('removes used reset links an hour past their expiry', async () => {
    answer = (sql) => (tableOf(sql) === 'identity.used_reset_links' ? 3 : 0);
    const removed = await retentionBatch();
    expect(removed.used_reset_links).to.equal(3);
    const call = calls.find((c) => tableOf(c.sql) === 'identity.used_reset_links')!;
    expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - HOUR);
    expect(call.sql).to.match(/expires_at < \$1 LIMIT \$2/);
  });

  it('trims the change log past 14 days, reading only the oldest rows by id', async () => {
    const removed = await retentionBatch();
    expect(removed.docstore_changes).to.equal(0);
    const call = calls.find((c) => tableOf(c.sql) === 'platform.docstore_changes')!;
    expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - 14 * 24 * HOUR);
    expect(call.sql).to.match(/ORDER BY id LIMIT \$2\) h WHERE h\.at < \$1/);
  });

  it('drops Slack thread links idle for 90 days, or SLACK_THREAD_MAP_TTL_SECONDS', async () => {
    const saved = process.env.SLACK_THREAD_MAP_TTL_SECONDS;
    try {
      delete process.env.SLACK_THREAD_MAP_TTL_SECONDS;
      answer = (sql) => (tableOf(sql) === 'integrations.slack_threads' ? 4 : 0);
      expect((await retentionBatch()).slack_threads).to.equal(4);
      const call = calls.find((c) => tableOf(c.sql) === 'integrations.slack_threads')!;
      expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - 90 * 24 * HOUR);
      expect(call.sql).to.match(/org_id = \$3 AND updated_at < \$1 LIMIT \$2/);
      expect(call.params[2], 'each organisation in its own unit').to.equal('o1');

      process.env.SLACK_THREAD_MAP_TTL_SECONDS = '60';
      calls = [];
      await retentionBatch();
      const short = calls.find((c) => tableOf(c.sql) === 'integrations.slack_threads')!;
      expect((short.params[0] as Date).getTime()).to.equal(now.getTime() - 60_000);
    } finally {
      if (saved === undefined) delete process.env.SLACK_THREAD_MAP_TTL_SECONDS;
      else process.env.SLACK_THREAD_MAP_TTL_SECONDS = saved;
    }
  });

  it('under the janitor, the change log keeps dataRetention.docstoreChangesDays', async () => {
    await sweeper().sweepBatch(resolveDataRetention({ docstoreChangesDays: 30 }, {}), {
      retentionTargets: true,
    });
    const call = calls.find((c) => tableOf(c.sql) === 'platform.docstore_changes')!;
    expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - 30 * 24 * HOUR);
  });

  it('never reads the sign-in history (the userActivities task does)', async () => {
    await sweeper().sweepOnce();
    expect(calls.some((c) => /user_activities|gauge_live_orgs/.test(c.sql))).to.equal(false);
  });

  it('runs another batch while a batch comes back full', async () => {
    answer = (sql, n) =>
      tableOf(sql) === 'platform.outbox' ? (n < 3 ? 5000 : 7) : 0;
    const removed = await sweeper().sweepOnce();
    expect(removed.outbox).to.equal(2 * 5000 + 7);
    expect(calls.filter((c) => tableOf(c.sql) === 'platform.outbox')).to.have.length(3);
  });

  it('a target that fails does not stop the others', async () => {
    answer = (sql) =>
      tableOf(sql) === 'oauth.access_tokens'
        ? new Error('permission denied')
        : tableOf(sql) === 'platform.outbox'
          ? 2
          : 0;
    const removed = await sweeper().sweepOnce();
    expect(removed).to.not.have.property('access_tokens');
    expect(removed.outbox).to.equal(2);
  });
});
