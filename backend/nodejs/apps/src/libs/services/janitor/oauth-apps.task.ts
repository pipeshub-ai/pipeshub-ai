import { retentionMs } from '../../janitor/data-retention';
import {
  getOAuthAppRepository,
  type OAuthAppRetentionRow,
} from '../../repositories/oauth-app';
import { getOAuthTokenRepository } from '../../repositories/oauth-token';
import { asOrg } from '../../repositories/pg-util';
import { docStore } from '../../repositories/store-select';
import {
  FIRST_PARTY_DEVICE_CLIENT_ID,
  PAT_APP_CLIENT_ID_PREFIX,
  SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
} from '../../../modules/oauth_provider/constants/constants';
import { forEachOrg } from './orgs';
import type { JanitorTask } from './types';

const BATCH = 200;

/** The per-org personal-token and service-token apps and the first-party device app: never purged. */
const isInternalClient = (clientId: string): boolean =>
  clientId === FIRST_PARTY_DEVICE_CLIENT_ID ||
  clientId.startsWith(PAT_APP_CLIENT_ID_PREFIX) ||
  clientId.startsWith(SERVICE_TOKEN_APP_CLIENT_ID_PREFIX);

export type OAuthAppCutoffs = { deleted: Date; dynamic: Date };

/**
 * Why the purge may remove the app, or null: a deleted app, not an internal client, deleted (`deletedAt`, else its last
 * change) before the deleted cutoff; or a live dynamically registered app created before the dynamic cutoff.
 */
export function oauthAppPurgeReason(
  app: OAuthAppRetentionRow,
  cutoffs: OAuthAppCutoffs,
): 'deleted' | 'dynamic' | null {
  if (app.isDeleted) {
    const deletedAt = app.deletedAt ?? app.updatedAt.getTime();
    return deletedAt < cutoffs.deleted.getTime() &&
      !isInternalClient(app.clientId)
      ? 'deleted'
      : null;
  }
  return app.isDynamic && app.createdAt < cutoffs.dynamic ? 'dynamic' : null;
}

/**
 * Removes deleted apps after `softDeleteGraceDays` and dynamically registered clients after `expiredAuthArtifactsDays`,
 * once nothing they issued is still live or newer than that cutoff, organisation by organisation, removed
 * organisations included. Tokens and codes go before the app row, so a crash leaves the app for the next run.
 */
export const oauthAppsTask: JanitorTask = {
  name: 'oauthApps',
  intervalMs: 6 * 3600_000,
  leased: true,
  defaultEnabled: true,
  defaultDryRun: true,
  settingKeys: ['softDeleteGraceDays', 'expiredAuthArtifactsDays'],
  available: () => docStore() === 'mongo' || !!process.env.PG_JOBS_URL,
  runBatch(ctx) {
    const cutoffs: OAuthAppCutoffs = {
      deleted: new Date(
        ctx.now.getTime() - retentionMs(ctx.settings, 'softDeleteGraceDays'),
      ),
      dynamic: new Date(
        ctx.now.getTime() -
          retentionMs(ctx.settings, 'expiredAuthArtifactsDays'),
      ),
    };
    const apps = getOAuthAppRepository();
    const tokens = getOAuthTokenRepository();
    return forEachOrg(ctx, { includeDeleted: true }, async (orgId, after) => {
      const org = orgId as string;
      const page = await apps.pageForRetention(org, { after, limit: BATCH });
      const result = {
        processed: page.length,
        deleted: 0,
        skipped: 0,
        failed: 0,
      };
      for (const app of page) {
        const reason = oauthAppPurgeReason(app, cutoffs);
        if (reason === null) continue;
        const cutoff = cutoffs[reason];
        const item = `client:${app.clientId}`;
        if (ctx.attempts.blocked(item)) {
          result.skipped += 1;
          continue;
        }
        try {
          await asOrg(org, async () => {
            if (await tokens.hasGrantRowsSince(app.clientId, cutoff)) {
              result.skipped += 1;
              return;
            }
            if (!ctx.task.dryRun) {
              await tokens.revokeAllForClient(app.clientId);
              await tokens.deleteUnusedCodesForClient(app.clientId);
              if (!(await apps.hardDelete(org, app.id))) return;
            }
            result.deleted += 1;
          });
          ctx.attempts.ok(item);
        } catch (error) {
          result.failed += 1;
          ctx.attempts.fail(item);
          ctx.logger.warn('OAuth app purge failed', {
            orgId: org,
            appId: app.id,
            reason,
            error: error instanceof Error ? error.message : String(error),
          });
        }
      }
      const last = page[page.length - 1];
      return { ...result, next: last && page.length >= BATCH ? last.id : null };
    });
  },
};
