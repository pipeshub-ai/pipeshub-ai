import { retentionMs } from '../../janitor/data-retention';
import { getOAuthAppRepository } from '../../repositories/oauth-app';
import { getOAuthTokenRepository } from '../../repositories/oauth-token';
import { asOrg } from '../../repositories/pg-util';
import { docStore } from '../../repositories/store-select';
import type { JanitorBatchResult, JanitorTask } from './types';

const BATCH = 200;

/**
 * Removes deleted apps and dynamically registered clients once nothing they issued is still live or newer than
 * `expiredAuthArtifactsDays`. Tokens and codes go before the app row, so a crash leaves the app for the next run.
 */
export const oauthAppsTask: JanitorTask = {
  name: 'oauthApps',
  intervalMs: 6 * 3600_000,
  leased: true,
  defaultEnabled: true,
  defaultDryRun: true,
  settingKeys: ['expiredAuthArtifactsDays'],
  available: () => docStore() === 'mongo' || !!process.env.PG_JOBS_URL,
  async runBatch(ctx) {
    const cutoff = new Date(ctx.now.getTime() - retentionMs(ctx.settings, 'expiredAuthArtifactsDays'));
    const after = typeof ctx.cursor.after === 'string' ? ctx.cursor.after : undefined;
    const apps = getOAuthAppRepository();
    const tokens = getOAuthTokenRepository();
    const page = await apps.purgeCandidates({ deletedBefore: cutoff, dynamicCreatedBefore: cutoff, after, limit: BATCH });
    const result: JanitorBatchResult = { processed: page.length, deleted: 0, skipped: 0, failed: 0, more: page.length === BATCH };
    for (const app of page) {
      const item = `client:${app.clientId}`;
      if (ctx.attempts.blocked(item)) {
        result.skipped += 1;
        continue;
      }
      try {
        await asOrg(app.orgId, async () => {
          if (await tokens.hasGrantRowsSince(app.clientId, cutoff)) {
            result.skipped += 1;
            return;
          }
          if (!ctx.task.dryRun) {
            await tokens.revokeAllForClient(app.clientId);
            await tokens.deleteUnusedCodesForClient(app.clientId);
            if (!(await apps.hardDelete(app.orgId, app.id))) return;
          }
          result.deleted += 1;
        });
        ctx.attempts.ok(item);
      } catch (error) {
        result.failed += 1;
        ctx.attempts.fail(item);
        ctx.logger.warn('OAuth app purge failed', {
          orgId: app.orgId,
          appId: app.id,
          reason: app.reason,
          error: error instanceof Error ? error.message : String(error),
        });
      }
    }
    const last = page[page.length - 1];
    result.cursor = result.more && last ? { after: last.cursor } : {};
    return result;
  },
};
