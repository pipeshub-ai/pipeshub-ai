import {
  DATA_RETENTION_BOUNDS,
  DAY_MS,
  retentionMs,
} from '../../janitor/data-retention';
import {
  getActivityRepository,
  type ActivityAgeRow,
  type ActivityKey,
  type ActivityRepository,
} from '../../repositories/activity';
import { docStore } from '../../repositories/store-select';
import { forEachOrg } from './orgs';
import type { JanitorTask } from './types';

const BATCH = 2000;

/**
 * `USER_ACTIVITY_RETENTION_DAYS`, which set this window before the janitor did: a shorter value still caps it, raised to
 * the `userActivitiesDays` floor. Null when unset or not a whole number of days.
 */
export function legacyActivityKeepMs(
  raw = process.env.USER_ACTIVITY_RETENTION_DAYS,
): number | null {
  if (raw === undefined || raw.trim() === '') return null;
  const days = Number(raw);
  if (!Number.isInteger(days) || days < 1) return null;
  return Math.max(days, DATA_RETENTION_BOUNDS.userActivitiesDays[0]) * DAY_MS;
}

/**
 * The rows of a page no read can return. Every read takes a person's newest live row of a type, so that row stays however
 * old it is (a sign-out from a year ago still ends a token issued before it); older rows of the same person and type,
 * removed rows and attempts with no person go. An account change that no pass has looked at yet stays too (`AccountChange`).
 */
export async function trimmableActivities(
  repo: Pick<ActivityRepository, 'newestLiveIds'>,
  orgId: string | null,
  rows: readonly ActivityAgeRow[],
): Promise<string[]> {
  const keys = new Map<string, ActivityKey>();
  for (const r of rows)
    if (r.userId && !r.isDeleted)
      keys.set(`${r.userId}|${r.activityType}`, {
        userId: r.userId,
        activityType: r.activityType,
      });
  const newest = new Set(await repo.newestLiveIds(orgId, [...keys.values()]));
  return rows.filter((r) => !r.unsettled && !newest.has(r.id)).map((r) => r.id);
}

/**
 * Sign-in history older than `userActivitiesDays` (see `trimmableActivities`), organisation by organisation, removed
 * organisations included: a removed one keeps each person's newest row like a live one until the org erase removes
 * the rest. Rows naming an organisation that no record holds any more all go. PostgreSQL installs trimmed this history before the janitor took it over, so only MongoDB starts in dry-run.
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
    runBatch(ctx) {
      const keepMs = Math.min(
        retentionMs(ctx.settings, 'userActivitiesDays'),
        legacyActivityKeepMs() ?? Number.POSITIVE_INFINITY,
      );
      const cutoff = new Date(ctx.now.getTime() - keepMs);
      const repo = getActivityRepository();
      const walk = {
        includeDeleted: true,
        unowned: true,
        vanished: (from: string | null) => repo.nextVanishedOrgId(from),
      };
      return forEachOrg(ctx, walk, async (orgId, after, { vanished }) => {
        // No read can reach the rows of an organisation that no longer exists, so all of them go, however new.
        const rows = await repo.pageOlderThan(orgId, {
          cutoff: vanished ? ctx.now : cutoff,
          after,
          limit: BATCH,
        });
        const doomed = vanished
          ? rows.map((r) => r.id)
          : await trimmableActivities(repo, orgId, rows);
        const deleted =
          ctx.task.dryRun || doomed.length === 0
            ? doomed.length
            : await repo.deleteByIds(orgId, doomed);
        const last = rows[rows.length - 1];
        return {
          processed: rows.length,
          deleted,
          skipped: rows.length - doomed.length,
          failed: 0,
          next: last && rows.length >= BATCH ? last.id : null,
        };
      });
    },
  };
}
