import { forOrg, orgContextStorage } from '../../../libs/context/orgContext';
import { envSeconds, retentionMs } from '../../../libs/janitor/data-retention';
import { getOrgEraseRepository } from '../../../libs/repositories/org-erase';
import type { OrgEraseRepository } from '../../../libs/repositories/org-erase';
import { docStore } from '../../../libs/repositories/store-select';
import type {
  JanitorBatchResult,
  JanitorContext,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { orgEraseHooks, type OrgEraseHooks } from '../../../libs/services/org-erase/hooks';
import {
  DELETED_ORG_STATE,
  type OrgEraser,
} from '../../../libs/services/org-erase/org-eraser';
import {
  orgLifecycleService,
  type OrgLifecycleService,
} from '../services/org-lifecycle.service';

export const ORG_PURGE_TASK = 'orgPurge';
const STAMP_BATCH = 500;
const DEACTIVATE_BATCH = 50;
const ERASE_BATCH = 5;

let installedEraser: OrgEraser | null = null;

/** Bound to the selected organisation, whatever context the tick itself runs in. */
const inOrg = <T>(orgId: string, fn: () => T): T =>
  orgContextStorage.exit(() => forOrg(orgId, `janitor.${ORG_PURGE_TASK}`, fn));

/** Called once at boot with the eraser; tests install their own. */
export const installOrgEraser = (eraser: OrgEraser | null): void => {
  installedEraser = eraser;
};

/** The eraser boot installed, or null before that (an edition's own selection of organisations erases through it too). */
export const installedOrgEraser = (): OrgEraser | null => installedEraser;

export interface OrgPurgeTaskDeps {
  repo(): OrgEraseRepository | null;
  eraser(): OrgEraser | null;
  lifecycle(): OrgLifecycleService | null;
  hooks(): OrgEraseHooks;
}

const defaultDeps: OrgPurgeTaskDeps = {
  repo: getOrgEraseRepository,
  eraser: installedOrgEraser,
  lifecycle: orgLifecycleService,
  hooks: orgEraseHooks,
};

/** `ORG_PURGE_GRACE_SECONDS` (tests) wins over `softDeleteGraceDays`. */
const graceMs = (ctx: JanitorContext): number => {
  const seconds = envSeconds('ORG_PURGE_GRACE_SECONDS', ctx.settings.env);
  return seconds !== null
    ? seconds * 1000
    : retentionMs(ctx.settings, 'softDeleteGraceDays');
};

/**
 * `orgPurge` (B7, B8): first stamps `deletedAt` on organisations deleted before deletes recorded it (their grace window
 * starts now), and deactivates every deleted organisation the delete could not (schedules, tokens, apps), live even in
 * dry run because it only takes access away. Then advances the erase of each deleted organisation whose grace window
 * has passed (`OrgEraser`): a dry run only asks the connectors service for counts and logs them.
 */
export function createOrgPurgeTask(deps: OrgPurgeTaskDeps = defaultDeps): JanitorTask {
  return {
    name: ORG_PURGE_TASK,
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: ['softDeleteGraceDays'],
    // shortcut: PostgreSQL keeps no deletedAt on organisations, so nothing is selected there; add it with a PG repository.
    available: () => docStore() === 'mongo',
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      const repo = deps.repo();
      const eraser = deps.eraser();
      const lifecycle = deps.lifecycle();
      if (!repo || !eraser || !lifecycle) return result;

      await repo.stampMissingDeletedAt(ctx.now, STAMP_BATCH);
      for (const org of await repo.listUndeactivated(DEACTIVATE_BATCH)) {
        try {
          await inOrg(org._id, () => lifecycle.deactivate(org._id));
        } catch (error: unknown) {
          result.failed += 1;
          ctx.logger.warn('Deleted org not deactivated; retried later', {
            orgId: org._id,
            errorType: error instanceof Error ? error.name : typeof error,
          });
        }
      }

      const cutoff = new Date(ctx.now.getTime() - graceMs(ctx));
      const due = await repo.listEraseDue(
        cutoff,
        deps.hooks().eligible(),
        ERASE_BATCH,
      );
      for (const org of due) {
        result.processed += 1;
        const item = `org:${org._id}`;
        if (ctx.attempts.blocked(item)) {
          result.skipped += 1;
          continue;
        }
        try {
          const outcome = await inOrg(org._id, () =>
            eraser.advance(org, ctx.now, {
              dryRun: ctx.task.dryRun,
              mode: 'deleted',
              state: DELETED_ORG_STATE,
            }),
          );
          if (outcome === 'erased' || outcome === 'dryRun') result.deleted += 1;
        } catch (error: unknown) {
          ctx.attempts.fail(item);
          result.failed += 1;
          ctx.logger.warn('Org purge step failed; retried later', {
            orgId: org._id,
            errorType: error instanceof Error ? error.name : typeof error,
          });
        }
      }
      return result;
    },
  };
}
