import { retentionMs } from '../../janitor/data-retention';
import { getMailLogRepository } from '../../repositories/mail-log';
import { forEachOrg } from './orgs';
import type { JanitorTask } from './types';

const BATCH = 5000;

/**
 * Sent-mail log rows older than `mailLogDays`, organisation by organisation (each in its own unit: the background
 * login holds nothing on the mail log). Nothing removed them before, so it starts in dry-run.
 */
export const mailLogTask: JanitorTask = {
  name: 'mailLog',
  intervalMs: 3600_000,
  leased: true,
  defaultEnabled: true,
  defaultDryRun: true,
  settingKeys: ['mailLogDays'],
  available: () => true,
  runBatch(ctx) {
    const cutoff = new Date(
      ctx.now.getTime() - retentionMs(ctx.settings, 'mailLogDays'),
    );
    const dryRun = ctx.task.dryRun;
    return forEachOrg(
      ctx,
      { includeDeleted: true, unowned: true },
      async (orgId) => {
        const { deleted } = await getMailLogRepository().purgeBatch(orgId, {
          cutoff,
          limit: BATCH,
          dryRun,
        });
        // a dry-run count does not shrink, so it moves on to the next organisation
        return {
          processed: deleted,
          deleted,
          skipped: 0,
          failed: 0,
          next: !dryRun && deleted === BATCH ? 'more' : null,
        };
      },
    );
  },
};
