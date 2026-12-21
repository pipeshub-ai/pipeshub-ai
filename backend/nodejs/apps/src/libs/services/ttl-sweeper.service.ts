import { Logger } from './logger.service';
import { spawnDetached, system, systemTick } from '../context/orgContext';
import { Tx, withJobsUow } from '../db';
import { emitPlatformEvent } from '../platform-events';
import { retentionCutoff } from '../../modules/notification/utils/notification-api.utils';
import { replayWindowSeconds } from '../context/envelope';
import { docStore } from '../repositories/store-select';
import { slackThreadLinkTtlSeconds } from '../repositories/slack-thread/types';
import { getIdentityPort } from '../repositories/identity';
import { asOrg, inUnit } from '../repositories/pg-util';
import { retentionMs, type ResolvedRetention } from '../janitor/data-retention';
import type { JanitorTask } from './janitor/types';

const DEFAULT_INTERVAL_MS = 60_000;
const BATCH = 5000;
const HOUR_MS = 3600_000;
const PUBLISHED_OUTBOX_KEEP_MS = 7 * 24 * HOUR_MS;
const DELEGATION_EVENTS_KEEP_MS = 400 * 24 * HOUR_MS;
// oauth.agent_call_events (migration oauth_0006) keeps its rows for 30 days, including rows an earlier release wrote.
const AGENT_CALL_EVENTS_KEEP_MS = 30 * 24 * HOUR_MS;
// A rollback follower trims behind itself; one more than 14 days behind cannot catch up anyway.
const DOCSTORE_CHANGES_KEEP_MS = 14 * 24 * HOUR_MS;

// a row stays an hour past its expiry so that a caller can still say "expired" rather than "unknown"
const expiredAnHourAgo = (now: Date): Date => new Date(now.getTime() - HOUR_MS);
const sum = (ns: number[]): number => ns.reduce((a, b) => a + b, 0);

interface Target {
  name: string;
  /** Deletes up to `$2` rows past the cutoff `$1`; the count of rows deleted is the row count. */
  sql: string;
  cutoff: (now: Date) => Date;
  /** Takes precedence over `cutoff` when the janitor passes the `dataRetention` settings. */
  cutoffFrom?: (r: ResolvedRetention, now: Date) => Date;
  /**
   * Counts (`n`) what `sql` would delete, with the same parameters. Only the `retentionSweep` targets have one: rows
   * nothing removed before, so they go only once that task's dry-run count has been checked.
   */
  countSql?: string;
  /**
   * A table the background login holds nothing on: `sql` and `countSql` also take the organisation (`$3`) and run in each
   * organisation's own unit, as the application role its row policy admits.
   */
  perOrg?: true;
}

// Rows of an unpartitioned table are found by ctid; a partitioned table has no usable ctid, so its primary key stands in.
const TARGETS: Target[] = [
  {
    name: 'notifications',
    sql: `/* pipeshub:platform.ttl_sweep_notifications */ DELETE FROM platform.notifications WHERE (org_id, created_at, id) IN
            (SELECT org_id, created_at, id FROM platform.notifications WHERE created_at < $1 LIMIT $2)`,
    cutoff: (now) => retentionCutoff(now),
  },
  {
    name: 'outbox',
    sql: `/* pipeshub:platform.ttl_sweep_outbox */ DELETE FROM platform.outbox
            WHERE ctid IN (SELECT ctid FROM platform.outbox WHERE status = 'published' AND published_at < $1 LIMIT $2)`,
    cutoff: (now) => new Date(now.getTime() - PUBLISHED_OUTBOX_KEEP_MS),
  },
  {
    name: 'access_tokens',
    sql: `/* pipeshub:oauth.ttl_sweep_access_tokens */ DELETE FROM oauth.access_tokens
            WHERE ctid IN (SELECT ctid FROM oauth.access_tokens WHERE expires_at < $1 LIMIT $2)`,
    cutoff: expiredAnHourAgo,
  },
  {
    name: 'refresh_tokens',
    sql: `/* pipeshub:oauth.ttl_sweep_refresh_tokens */ DELETE FROM oauth.refresh_tokens
            WHERE ctid IN (SELECT ctid FROM oauth.refresh_tokens WHERE expires_at < $1 LIMIT $2)`,
    cutoff: expiredAnHourAgo,
  },
  {
    name: 'authorization_codes',
    sql: `/* pipeshub:oauth.ttl_sweep_authorization_codes */ DELETE FROM oauth.authorization_codes
            WHERE ctid IN (SELECT ctid FROM oauth.authorization_codes WHERE expires_at < $1 LIMIT $2)`,
    cutoff: expiredAnHourAgo,
  },
  {
    name: 'device_authorizations',
    sql: `/* pipeshub:oauth.ttl_sweep_device_authorizations */ DELETE FROM oauth.device_authorizations
            WHERE ctid IN (SELECT ctid FROM oauth.device_authorizations WHERE expires_at < $1 LIMIT $2)`,
    cutoff: expiredAnHourAgo,
  },
  {
    name: 'agent_registrations',
    sql: `/* pipeshub:oauth.ttl_sweep_agent_registrations */ DELETE FROM oauth.agent_registrations
            WHERE ctid IN (SELECT ctid FROM oauth.agent_registrations WHERE purge_at < $1 LIMIT $2)`,
    cutoff: (now) => now,
  },
  {
    name: 'delegation_events',
    sql: `/* pipeshub:oauth.ttl_sweep_delegation_events */ DELETE FROM oauth.delegation_events
            WHERE ctid IN (SELECT ctid FROM oauth.delegation_events WHERE created_at < $1 LIMIT $2)`,
    cutoff: (now) => new Date(now.getTime() - DELEGATION_EVENTS_KEEP_MS),
  },
  {
    name: 'session_families',
    sql: `/* pipeshub:identity.ttl_sweep_session_families */ DELETE FROM identity.session_families
            WHERE ctid IN (SELECT ctid FROM identity.session_families WHERE expires_at < $1 LIMIT $2)`,
    cutoff: expiredAnHourAgo,
  },
  {
    // an expired link is refused by its signature, so the row that marks it used guards nothing any more
    name: 'used_reset_links',
    sql: `/* pipeshub:identity.ttl_sweep_used_reset_links */ DELETE FROM identity.used_reset_links
            WHERE ctid IN (SELECT ctid FROM identity.used_reset_links WHERE expires_at < $1 LIMIT $2)`,
    countSql: `/* pipeshub:identity.ttl_count_used_reset_links */ SELECT count(*)::int AS n FROM
            (SELECT 1 FROM identity.used_reset_links WHERE expires_at < $1 LIMIT $2) h`,
    cutoff: expiredAnHourAgo,
  },
  {
    // `at` has no index and rises with `id`, which has one: each statement reads only the oldest rows by id, so it stays bounded
    // when nothing is due. A row older than a younger one ahead of it (writers' clocks) goes on a later pass.
    name: 'docstore_changes',
    sql: `/* pipeshub:platform.ttl_sweep_docstore_changes */ DELETE FROM platform.docstore_changes WHERE ctid IN
            (SELECT h.ctid FROM (SELECT ctid, at FROM platform.docstore_changes ORDER BY id LIMIT $2) h WHERE h.at < $1)`,
    countSql: `/* pipeshub:platform.ttl_count_docstore_changes */ SELECT count(*)::int AS n FROM
            (SELECT at FROM platform.docstore_changes ORDER BY id LIMIT $2) h WHERE h.at < $1`,
    cutoff: (now) => new Date(now.getTime() - DOCSTORE_CHANGES_KEEP_MS),
    cutoffFrom: (r, now) =>
      new Date(now.getTime() - retentionMs(r, 'docstoreChangesDays')),
  },
  {
    name: 'agent_call_events',
    sql: `/* pipeshub:oauth.ttl_sweep_agent_call_events */ DELETE FROM oauth.agent_call_events
            WHERE ctid IN (SELECT ctid FROM oauth.agent_call_events WHERE created_at < $1 LIMIT $2)`,
    cutoff: (now) => new Date(now.getTime() - AGENT_CALL_EVENTS_KEEP_MS),
  },
  {
    name: 'consumer_inbox',
    sql: `/* pipeshub:platform.ttl_sweep_consumer_inbox */ DELETE FROM platform.consumer_inbox
            WHERE ctid IN (SELECT ctid FROM platform.consumer_inbox WHERE received_at < $1 LIMIT $2)`,
    cutoff: (now) => new Date(now.getTime() - replayWindowSeconds() * 1000),
  },
  {
    // a link read refreshes updated_at, so only threads idle for the whole window go
    name: 'slack_threads',
    perOrg: true,
    sql: `/* pipeshub:integrations.ttl_sweep_slack_threads */ DELETE FROM integrations.slack_threads
            WHERE ctid IN (SELECT ctid FROM integrations.slack_threads WHERE org_id = $3 AND updated_at < $1 LIMIT $2)`,
    countSql: `/* pipeshub:integrations.ttl_count_slack_threads */ SELECT count(*)::int AS n FROM
            (SELECT 1 FROM integrations.slack_threads WHERE org_id = $3 AND updated_at < $1 LIMIT $2) h`,
    cutoff: (now) =>
      new Date(now.getTime() - slackThreadLinkTtlSeconds() * 1000),
  },
];

/**
 * Removes what the document store no longer shows: notifications past retention, delivered outbox rows, expired OAuth tokens,
 * codes and device authorizations, delegation events past their retention (the work Mongo's TTL indexes did), and consumer
 * inbox rows past the replay window (the `ttlSweep` task). The targets with a `countSql` (used password-reset links, idle
 * Slack thread links, and change log rows past `dataRetention.docstoreChangesDays`, 14 days without the janitor's settings)
 * are the `retentionSweep` task's. Runs as the jobs role across every org (Slack thread links: in each org's own unit), in
 * batches so no pass holds a long lock.
 * Sign-in history is the janitor's `userActivities` task.
 */
export class TtlSweeper {
  private timer: NodeJS.Timeout | null = null;
  private running = false;

  constructor(
    private readonly logger: Logger,
    private readonly intervalMs: number = DEFAULT_INTERVAL_MS,
    private readonly clock: () => Date = () => new Date(),
  ) {}

  start(): void {
    if (this.timer) return;
    // the timer outlives the caller's context: a tick must not carry whichever org was bound when it was created
    this.timer = spawnDetached(() =>
      setInterval(
        systemTick(() => void this.sweepOnce(), 'ttl-sweeper'),
        this.intervalMs,
      ),
    );
    this.timer.unref();
    this.logger.info('TTL sweeper started', { intervalMs: this.intervalMs });
  }

  async stop(): Promise<void> {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    while (this.running) await new Promise((r) => setTimeout(r, 25));
  }

  /** One pass over every `ttlSweep` target; a target that fails is logged and does not stop the others. Returns rows removed per target. */
  async sweepOnce(): Promise<Record<string, number>> {
    return (await this.sweep(undefined, true, false, false)).removed;
  }

  /**
   * One batch per target (the janitor's unit): `more` when a target removed a full batch, `failed` the targets that
   * failed.
   */
  async sweepBatch(
    retention?: ResolvedRetention,
    opts: { retentionTargets?: boolean; dryRun?: boolean } = {},
  ): Promise<{
    removed: Record<string, number>;
    more: boolean;
    failed: number;
  }> {
    return this.sweep(retention, false, !!opts.retentionTargets, !!opts.dryRun);
  }

  /** With `dryRun`, `removed` is what each target would remove (one batch's worth at most). */
  private async sweep(
    retention: ResolvedRetention | undefined,
    untilDone: boolean,
    retentionTargets: boolean,
    dryRun: boolean,
  ): Promise<{
    removed: Record<string, number>;
    more: boolean;
    failed: number;
  }> {
    if (this.running) return { removed: {}, more: false, failed: 0 };
    this.running = true;
    const removed: Record<string, number> = {};
    let more = false;
    let failed = 0;
    try {
      const now = this.clock();
      for (const t of TARGETS) {
        const countSql = t.countSql;
        if ((countSql !== undefined) !== retentionTargets) continue;
        const cutoff =
          retention && t.cutoffFrom
            ? t.cutoffFrom(retention, now)
            : t.cutoff(now);
        if (dryRun) {
          if (countSql === undefined) continue;
          const counted = await this.guarded(
            t.name,
            removed,
            async () =>
              sum(
                await this.each(
                  t,
                  cutoff,
                  async (k, params) =>
                    (await k.query<{ n: number }>(countSql, params)).rows[0]
                      ?.n ?? 0,
                ),
              ),
            false,
          );
          if (!counted) failed += 1;
          continue;
        }
        const ok = await this.guarded(t.name, removed, async () => {
          let full: boolean;
          let total = 0;
          do {
            const counts = await this.each(
              t,
              cutoff,
              async (k, params) => (await k.query(t.sql, params)).rowCount ?? 0,
            );
            total += sum(counts);
            full = counts.some((n) => n === BATCH);
          } while (untilDone && full);
          if (full) more = true;
          return total;
        });
        if (!ok) failed += 1;
      }
      const total = Object.values(removed).reduce((a, b) => a + b, 0);
      if (total > 0)
        this.logger.info(
          dryRun
            ? 'TTL sweep dry-run: rows it would remove'
            : 'TTL sweep removed rows',
          removed,
        );
    } finally {
      this.running = false;
    }
    return { removed, more, failed };
  }

  private async guarded(
    name: string,
    removed: Record<string, number>,
    run: () => Promise<number>,
    countsRemoved = true,
  ): Promise<boolean> {
    try {
      removed[name] = await run();
      if (removed[name] && countsRemoved)
        emitPlatformEvent('docstore.ttl.swept', {
          target: name,
          removed: removed[name],
        });
      return true;
    } catch (error) {
      emitPlatformEvent('docstore.ttl.sweep_failed', { target: name });
      this.logger.error('TTL sweep failed', {
        target: name,
        error: error instanceof Error ? error.message : String(error),
      });
      return false;
    }
  }

  /** One batch of `t`: as the jobs role across organisations, or (`perOrg`) one per organisation in its own unit. */
  private async each(
    t: Target,
    cutoff: Date,
    run: (k: Tx, params: unknown[]) => Promise<number>,
  ): Promise<number[]> {
    if (!t.perOrg) return [await this.inJobs((k) => run(k, [cutoff, BATCH]))];
    const counts: number[] = [];
    for (const org of await this.orgIds())
      counts.push(await this.inOrg(org, (k) => run(k, [cutoff, BATCH, org])));
    return counts;
  }

  private inJobs<T>(fn: (k: Tx) => Promise<T>): Promise<T> {
    return system('ttl-sweeper', () => withJobsUow({ write: true }, fn));
  }

  private inOrg<T>(orgId: string, fn: (k: Tx) => Promise<T>): Promise<T> {
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true, fresh: true }, fn),
    );
  }

  /** Every organisation, removed ones included: what they left lapses too. */
  private async orgIds(): Promise<string[]> {
    const port = getIdentityPort();
    const ids: string[] = [];
    for (
      let o = await port.nextOrgId(null, true);
      o !== null;
      o = await port.nextOrgId(o, true)
    )
      ids.push(o);
    return ids;
  }
}

/**
 * The sweeper as the janitor's `ttlSweep` task. Unleased, as before: every replica sweeps, which is harmless for
 * `DELETE ... LIMIT`. Its rows are already past what any screen shows, so it has no dry-run count: in dry-run it
 * skips the pass.
 */
export function createTtlSweepTask(
  logger: Logger,
  sweeper: TtlSweeper = new TtlSweeper(logger),
): JanitorTask {
  return {
    name: 'ttlSweep',
    intervalMs: DEFAULT_INTERVAL_MS,
    leased: false,
    defaultEnabled: true,
    defaultDryRun: false,
    settingKeys: [],
    available: () => docStore() === 'postgres' && !!process.env.PG_JOBS_URL,
    async runBatch(ctx) {
      if (ctx.task.dryRun)
        return { processed: 0, deleted: 0, skipped: 0, failed: 0, more: false };
      const { removed, more, failed } = await sweeper.sweepBatch(ctx.settings);
      const deleted = Object.values(removed).reduce((a, b) => a + b, 0);
      return { processed: deleted, deleted, skipped: 0, failed, more };
    },
  };
}

/**
 * Rows the store did not remove before: used password-reset links past their expiry, Slack thread links idle past their
 * window, and change log rows past `docstoreChangesDays`. Starts in dry-run, where it counts one batch per target.
 */
export function createRetentionSweepTask(
  logger: Logger,
  sweeper: TtlSweeper = new TtlSweeper(logger),
): JanitorTask {
  return {
    name: 'retentionSweep',
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: ['docstoreChangesDays'],
    available: () => docStore() === 'postgres' && !!process.env.PG_JOBS_URL,
    async runBatch(ctx) {
      const { removed, more, failed } = await sweeper.sweepBatch(ctx.settings, {
        retentionTargets: true,
        dryRun: ctx.task.dryRun,
      });
      const deleted = Object.values(removed).reduce((a, b) => a + b, 0);
      // a dry-run count does not shrink, so it never asks for another batch
      return {
        processed: deleted,
        deleted,
        skipped: 0,
        failed,
        more: !ctx.task.dryRun && more,
      };
    },
  };
}
