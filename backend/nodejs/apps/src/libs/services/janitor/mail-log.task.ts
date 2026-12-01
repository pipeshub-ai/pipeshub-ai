import { retentionMs } from '../../janitor/data-retention';
import { getMailLogRepository } from '../../repositories/mail-log';
import { docStore } from '../../repositories/store-select';
import type { JanitorTask } from './types';

const BATCH = 5000;

/** Sent-mail log rows older than `mailLogDays`. Nothing removed them before, so it starts in dry-run. */
export const mailLogTask: JanitorTask = {
  name: 'mailLog',
  intervalMs: 3600_000,
  leased: true,
  defaultEnabled: true,
  defaultDryRun: true,
  settingKeys: ['mailLogDays'],
  available: () => docStore() === 'mongo' || !!process.env.PG_JOBS_URL,
  async runBatch(ctx) {
    const { deleted } = await getMailLogRepository().purgeBatch({
      cutoff: new Date(
        ctx.now.getTime() - retentionMs(ctx.settings, 'mailLogDays'),
      ),
      limit: BATCH,
      dryRun: ctx.task.dryRun,
    });
    // a dry-run count does not shrink, so it never asks for another batch
    return {
      processed: deleted,
      deleted,
      skipped: 0,
      failed: 0,
      more: !ctx.task.dryRun && deleted === BATCH,
    };
  },
};
