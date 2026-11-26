import { expect } from 'chai';
import sinon from 'sinon';
import {
  TtlSweeper,
  activityRetentionDays,
} from '../../../src/libs/services/ttl-sweeper.service';

describe('USER_ACTIVITY_RETENTION_DAYS', () => {
  // the default is read from the environment, so a developer's own setting must not reach the test
  let saved: string | undefined;
  beforeEach(() => {
    saved = process.env.USER_ACTIVITY_RETENTION_DAYS;
    delete process.env.USER_ACTIVITY_RETENTION_DAYS;
  });
  afterEach(() => {
    if (saved === undefined) delete process.env.USER_ACTIVITY_RETENTION_DAYS;
    else process.env.USER_ACTIVITY_RETENTION_DAYS = saved;
  });

  it('defaults to 90 days and takes a whole number of days', () => {
    expect(activityRetentionDays()).to.equal(90);
    expect(activityRetentionDays(undefined)).to.equal(90);
    expect(activityRetentionDays(' ')).to.equal(90);
    expect(activityRetentionDays('30')).to.equal(30);
  });

  it('refuses anything else, naming the setting', () => {
    for (const bad of ['0', '-1', '1.5', 'ninety', '7d'])
      expect(() => activityRetentionDays(bad)).to.throw(/USER_ACTIVITY_RETENTION_DAYS/);
  });
});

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
    sinon
      .stub(TtlSweeper.prototype as unknown as { inJobs: unknown }, 'inJobs')
      .callsFake(async (fn: unknown) => {
        const k = {
          query: async (sql: string, params: unknown[] = []) => {
            calls.push({ sql, params });
            if (sql.includes('gauge_live_orgs')) return { rows: [], rowCount: 0 };
            const n = answer(sql, calls.filter((c) => c.sql === sql).length);
            if (n instanceof Error) throw n;
            return { rows: [], rowCount: n };
          },
        };
        return (fn as (k: unknown) => Promise<unknown>)(k);
      });
  });
  afterEach(() => sinon.restore());

  const sweeper = (): TtlSweeper =>
    new TtlSweeper({ info: sinon.stub(), error: sinon.stub() } as never, 60_000, () => now, 90);

  it('removes used reset links an hour past their expiry', async () => {
    answer = (sql) => (tableOf(sql) === 'identity.used_reset_links' ? 3 : 0);
    const removed = await sweeper().sweepOnce();
    expect(removed.used_reset_links).to.equal(3);
    const call = calls.find((c) => tableOf(c.sql) === 'identity.used_reset_links')!;
    expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - HOUR);
    expect(call.sql).to.match(/expires_at < \$1 LIMIT \$2/);
  });

  it('trims the change log past 14 days, reading only the oldest rows by id', async () => {
    const removed = await sweeper().sweepOnce();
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
      expect((await sweeper().sweepOnce()).slack_threads).to.equal(4);
      const call = calls.find((c) => tableOf(c.sql) === 'integrations.slack_threads')!;
      expect((call.params[0] as Date).getTime()).to.equal(now.getTime() - 90 * 24 * HOUR);
      expect(call.sql).to.match(/updated_at < \$1 LIMIT \$2/);

      process.env.SLACK_THREAD_MAP_TTL_SECONDS = '60';
      calls = [];
      await sweeper().sweepOnce();
      const short = calls.find((c) => tableOf(c.sql) === 'integrations.slack_threads')!;
      expect((short.params[0] as Date).getTime()).to.equal(now.getTime() - 60_000);
    } finally {
      if (saved === undefined) delete process.env.SLACK_THREAD_MAP_TTL_SECONDS;
      else process.env.SLACK_THREAD_MAP_TTL_SECONDS = saved;
    }
  });

  it('runs another batch while a batch comes back full', async () => {
    answer = (sql, n) =>
      tableOf(sql) === 'platform.docstore_changes' ? (n < 3 ? 5000 : 7) : 0;
    const removed = await sweeper().sweepOnce();
    expect(removed.docstore_changes).to.equal(2 * 5000 + 7);
    expect(calls.filter((c) => tableOf(c.sql) === 'platform.docstore_changes')).to.have.length(3);
  });

  it('a target that fails does not stop the others', async () => {
    answer = (sql) =>
      tableOf(sql) === 'identity.used_reset_links'
        ? new Error('permission denied')
        : tableOf(sql) === 'platform.docstore_changes'
          ? 2
          : 0;
    const removed = await sweeper().sweepOnce();
    expect(removed).to.not.have.property('used_reset_links');
    expect(removed.docstore_changes).to.equal(2);
  });
});
