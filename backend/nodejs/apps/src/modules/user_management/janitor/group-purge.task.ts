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
 * `groupPurge` (USER-09): hard-deletes deleted permission groups once `softDeleteGraceDays` has passed since the delete
 * (`GROUP_PURGE_GRACE_SECONDS` overrides it for tests). `admin` and `everyone` groups are never touched. Dry-run by
 * default.
 */
export function createGroupPurgeTask(
  overrides: Partial<GroupPurgeDeps> = {},
): JanitorTask {
  const deps: GroupPurgeDeps = {
    orgs: activeOrgIds,
    groups: getGroupRepository,
    afterPurge: async () => undefined,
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
      const after = typeof ctx.cursor.org === 'string' ? ctx.cursor.org : '';
      const orgId = (await deps.orgs()).sort().find((id) => id > after);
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
      await forEnumeratedOrg(orgId, `janitor.${NAME}`, async () => {
        for (const group of await deps.groups().listPurgeDue(orgId, cutoff, BATCH)) {
          result.processed += 1;
          if (ctx.task.dryRun) {
            result.deleted += 1;
            continue;
          }
          try {
            if (await deps.groups().purgeDeleted(orgId, String(group._id), cutoff)) {
              result.deleted += 1;
              await deps.afterPurge(group);
            }
          } catch {
            result.failed += 1;
          }
        }
      });
      result.more = true;
      result.cursor = { org: orgId };
      return result;
    },
  };
}
