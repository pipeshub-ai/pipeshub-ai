import { getIdentityPort } from '../../../libs/repositories/identity';
import { asOrg } from '../../../libs/repositories/pg-util';
import { getProjectRepository } from '../../../libs/repositories/project';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import type { AppConfig } from '../../tokens_manager/config/config';
import { checkFileAccess } from '../services/project-access-mark';

/** Checks a minute, all organizations together: of projects whose access was given lately, and of ones never checked. */
export const MARKED_A_RUN = 50;
export const NEVER_CHECKED_A_RUN = 25;
/** A run ends after this long, well within what the janitor allows, and the next one goes on from there. */
const RUN_MS = 2 * 60_000;
/** The connectors service is down: it is asked again at the next run. */
const FAILURES_IN_A_ROW = 3;

/**
 * `projectFileAccess`: takes away what projects' files give and the projects don't (`project-access-mark.ts`), also
 * after a restart, for a grant another server sent, and for an owner who is deactivated or never comes back. One run is
 * a walk over the organizations, each in its own scope, so it needs no cross-organization reads. Projects from before
 * the check existed are taken once each, at most `NEVER_CHECKED_A_RUN` a minute.
 */
export function createProjectFileAccessTask(
  appConfig: AppConfig,
  check: typeof checkFileAccess = checkFileAccess,
): JanitorTask {
  return {
    name: 'projectFileAccess',
    intervalMs: 60_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: false,
    settingKeys: [],
    available: () => true,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
        cursor: {},
      };
      if (ctx.task.dryRun) return result;
      const left = { marked: MARKED_A_RUN, never: NEVER_CHECKED_A_RUN };
      const until = Date.now() + RUN_MS;
      const over = (): boolean =>
        ctx.signal?.aborted === true || Date.now() > until;
      let inARow = 0;
      const identity = getIdentityPort();
      const { org, after } = ctx.cursor;
      let orgId =
        typeof org === 'string' ? org : await identity.nextOrgId(null, false);
      let afterId = typeof after === 'string' ? after : undefined;
      // Where the next run goes on, should this one end early.
      result.cursor = { ...ctx.cursor };

      /** False when this run ends here. */
      const checkSome = async (
        id: string,
        kind: 'marked' | 'never',
      ): Promise<boolean> => {
        if (left[kind] === 0) return true;
        const rows = await getProjectRepository().listAccessToCheck(
          id,
          kind === 'never',
          left[kind],
          kind === 'marked' ? afterId : undefined,
        );
        for (const { projectId, mark } of rows) {
          if (over()) return false;
          left[kind] -= 1;
          result.processed += 1;
          if (kind === 'marked') result.cursor = { org: id, after: projectId };
          try {
            result.deleted += await check(appConfig, id, projectId, mark);
            inARow = 0;
          } catch (error) {
            result.failed += 1;
            inARow += 1;
            ctx.logger.warn('Access to project files could not be checked', {
              orgId: id,
              projectId,
              error: error instanceof Error ? error.message : String(error),
            });
            if (inARow === FAILURES_IN_A_ROW) return false;
          }
        }
        return kind === 'never' || left.marked > 0;
      };

      while (orgId !== null) {
        const id = orgId;
        const goOn = await asOrg(
          id,
          async () =>
            (await checkSome(id, 'marked')) && (await checkSome(id, 'never')),
        );
        if (!goOn || over()) return result;
        afterId = undefined;
        orgId = await identity.nextOrgId(id, false);
        result.cursor = orgId === null ? {} : { org: orgId };
      }
      return result;
    },
  };
}
