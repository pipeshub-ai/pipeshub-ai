import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { envSeconds, retentionMs } from '../../../libs/janitor/data-retention';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import {
  getGroupRepository,
  type GroupDto,
  type GroupRepository,
} from '../../../libs/repositories/group';
import { docStore } from '../../../libs/repositories/store-select';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';

const NAME = 'groupPurge';
const BATCH = 200;

export interface GroupPurgeDeps {
  orgs: () => Promise<string[]>;
  groups: () => Pick<GroupRepository, 'listPurgeDue' | 'purgeDeleted'>;
  /** Runs after a group is gone (an edition removes what still names it). */
  afterPurge: (group: GroupDto) => Promise<void>;
}

/**
 * `groupPurge`: hard-deletes deleted permission groups once `softDeleteGraceDays` has passed since the delete
 * (`GROUP_PURGE_GRACE_SECONDS` overrides it for tests). `admin` and `everyone` groups are never touched. Dry-run by
 * default.
 */
export function createGroupPurgeTask(
  overrides: Partial<GroupPurgeDeps> = {},
): JanitorTask {
  const deps: GroupPurgeDeps = {
    orgs: activeOrgIds,
    groups: getGroupRepository,
    afterPurge: () => Promise.resolve(),
    ...overrides,
  };
  return {
    name: NAME,
    intervalMs: 60 * 60_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: ['softDeleteGraceDays'],
    available: () => docStore() !== 'postgres' || !!process.env.PG_JOBS_URL,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      const at = typeof ctx.cursor.org === 'string' ? ctx.cursor.org : '';
      // `after` set: the organisation the cursor names has more due groups; otherwise the next organisation
      const after =
        typeof ctx.cursor.after === 'string' ? ctx.cursor.after : undefined;
      const orgId =
        after !== undefined && at
          ? at
          : (await deps.orgs()).sort().find((id) => id > at);
      if (!orgId) {
        result.cursor = {};
        return result;
      }
      const override = envSeconds('GROUP_PURGE_GRACE_SECONDS');
      const grace =
        override === null
          ? retentionMs(ctx.settings, 'softDeleteGraceDays')
          : override * 1000;
      const cutoff = new Date(ctx.now.getTime() - grace);
      let next: string | undefined;
      await forEnumeratedOrg(orgId, `janitor.${NAME}`, async () => {
        const page = await deps
          .groups()
          .listPurgeDue(orgId, cutoff, BATCH, after);
        const last = page[page.length - 1];
        if (page.length === BATCH && last) next = last._id;
        for (const group of page) {
          const item = `group:${group._id}`;
          if (ctx.attempts.blocked(item)) {
            result.skipped += 1;
            continue;
          }
          result.processed += 1;
          if (ctx.task.dryRun) {
            result.deleted += 1;
            continue;
          }
          try {
            if (await deps.groups().purgeDeleted(orgId, group._id, cutoff)) {
              result.deleted += 1;
              await deps.afterPurge(group);
            }
            ctx.attempts.ok(item);
          } catch (error) {
            result.failed += 1;
            ctx.attempts.fail(item);
            ctx.logger.warn('Group purge failed', {
              orgId,
              groupId: group._id,
              error: error instanceof Error ? error.message : String(error),
            });
          }
        }
      });
      result.more = true;
      result.cursor =
        next === undefined ? { org: orgId } : { org: orgId, after: next };
      return result;
    },
  };
}
