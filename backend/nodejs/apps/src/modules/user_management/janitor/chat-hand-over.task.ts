import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { docStore } from '../../../libs/repositories/store-select';
import {
  getUserRepository,
  type UserRepository,
} from '../../../libs/repositories/user';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { orgErasureJobsAvailable } from '../../agent-harness/config';
import { PrincipalDeletionService } from '../services/principal-deletion.service';

const NAME = 'chatHandOver';
/** Accounts one run takes in an organisation, the longest removed first; the rest wait for the next run. */
const BATCH = 500;
/** A delete hands over itself, right after it removed the account: the task leaves it this long. */
const SETTLE_MS = 5 * 60_000;

/** Whether the task runs on this install: where a delete may hand chats over, and the organisations can be listed. */
export const chatHandOverRuns = (): boolean =>
  orgErasureJobsAvailable() &&
  (docStore() !== 'postgres' || !!process.env.PG_JOBS_URL);

export interface ChatHandOverDeps {
  orgs: () => Promise<string[]>;
  users: () => Pick<UserRepository, 'listChatHandOversDue'>;
  deletion: () => Pick<PrincipalDeletionService, 'handOverRemoved'>;
}

/**
 * `chatHandOver`: erases or hands over the chats of removed accounts where the delete itself could not (it failed, or the
 * process stopped, after the account was removed). Not a dry run by default, unlike `userPurge`: it finishes a delete an
 * admin asked for. It has no attempt limit; an account that keeps failing is logged on every run.
 */
export function createChatHandOverTask(
  overrides: Partial<ChatHandOverDeps> = {},
): JanitorTask {
  const deps: ChatHandOverDeps = {
    orgs: activeOrgIds,
    users: getUserRepository,
    deletion: () => new PrincipalDeletionService(),
    ...overrides,
  };
  return {
    name: NAME,
    intervalMs: 15 * 60_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: false,
    settingKeys: [],
    available: chatHandOverRuns,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      const at = typeof ctx.cursor.org === 'string' ? ctx.cursor.org : '';
      const orgId = (await deps.orgs()).sort().find((id) => id > at);
      if (!orgId) {
        result.cursor = {};
        return result;
      }
      const cutoff = new Date(ctx.now.getTime() - SETTLE_MS);
      await forEnumeratedOrg(orgId, `janitor.${NAME}`, async () => {
        const due = await deps
          .users()
          .listChatHandOversDue(orgId, cutoff, BATCH);
        for (const user of due) {
          if (ctx.signal?.aborted) break;
          result.processed += 1;
          if (ctx.task.dryRun) {
            result.deleted += 1;
            continue;
          }
          try {
            if (await deps.deletion().handOverRemoved(user)) {
              result.deleted += 1;
              ctx.logger.info('chats of a removed account handed over', {
                orgId,
                userId: user._id,
              });
            } else result.skipped += 1;
          } catch (error) {
            result.failed += 1;
            ctx.logger.error('chats of a removed account not handed over', {
              orgId,
              userId: user._id,
              errorType: error instanceof Error ? error.name : typeof error,
            });
          }
        }
      });
      result.more = true;
      result.cursor = { org: orgId };
      return result;
    },
  };
}
