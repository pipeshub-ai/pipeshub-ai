import { retentionMs } from '../../janitor/data-retention';
import { getActivityRepository } from '../../repositories/activity';
import { docStore } from '../../repositories/store-select';
import type { JanitorTask } from './types';

const BATCH = 2000;

/**
 * Sign-in history older than `userActivitiesDays`, keeping each person's newest row of each type (what the sign-out
 * and password-change checks read). PostgreSQL installs trimmed this history before the janitor took it over, so only
 * MongoDB starts in dry-run.
 */
export function createUserActivitiesTask(): JanitorTask {
  return {
    name: 'userActivities',
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: docStore() !== 'postgres',
    settingKeys: ['userActivitiesDays'],
    available: () => docStore() === 'mongo' || !!process.env.PG_JOBS_URL,
    async runBatch(ctx) {
      const after = typeof ctx.cursor.after === 'string' ? ctx.cursor.after : undefined;
      const page = await getActivityRepository().purgeBatch({
        cutoff: new Date(ctx.now.getTime() - retentionMs(ctx.settings, 'userActivitiesDays')),
        limit: BATCH,
        after,
        dryRun: ctx.task.dryRun,
      });
      return {
        processed: page.scanned,
        deleted: page.deleted,
        skipped: page.kept,
        failed: 0,
        more: page.next !== null,
        cursor: page.next === null ? {} : { after: page.next },
      };
    },
  };
}
