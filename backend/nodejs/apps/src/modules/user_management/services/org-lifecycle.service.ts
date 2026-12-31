/**
 * What a deleted organisation loses at once, before its grace window ends: its connectors' schedules, and every token,
 * personal access token, OAuth app and delegation through which anything could still act for it. Every step can run
 * again: the delete runs it, and the org purge task runs it again for a deleted organisation it has not completed for.
 */
import type { Logger } from '../../../libs/services/logger.service';
import { getOAuthTokenRepository } from '../../../libs/repositories/oauth-token';
import {
  getOAuthAppRepository,
  OAuthAppStatus,
} from '../../../libs/repositories/oauth-app';
import { getDelegationRepository } from '../../../libs/repositories/delegation';
import { getUserRepository } from '../../../libs/repositories/user';
import { getOrgEraseRepository } from '../../../libs/repositories/org-erase';
import type { OrgEraseHooks } from '../../../libs/services/org-erase/hooks';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../oauth_provider/constants/constants';
import { forgetOrgLiveness } from '../../../libs/utils/org-liveness';

const APP_PAGE = 200;

export interface OrgLifecycleDeps {
  /** Removes every schedule of the organisation's connectors, interval and cron. */
  removeSchedules(orgId: string): Promise<void>;
  hooks(): OrgEraseHooks;
  logger: Logger;
}

export class OrgLifecycleService {
  constructor(private readonly deps: OrgLifecycleDeps) {}

  /**
   * The edition's own (first: it may stop what costs), schedules, then access. A failed step is logged and the rest
   * still run; the org is marked deactivated only when all succeeded, so the purge task runs it again otherwise.
   */
  async deactivate(orgId: string): Promise<{ apps: number; users: number }> {
    // This process's sessions of the org end now; the others' within the liveness window.
    forgetOrgLiveness(orgId);
    const failed: string[] = [];
    const step = async (
      name: string,
      run: () => Promise<unknown>,
    ): Promise<void> => {
      try {
        await run();
      } catch (error) {
        failed.push(name);
        this.deps.logger.error('Deleted org deactivation step failed', {
          orgId,
          step: name,
          error: error instanceof Error ? error.message : String(error),
        });
      }
    };
    await step('edition', () => this.deps.hooks().onDeactivate(orgId));
    await step('schedules', () => this.deps.removeSchedules(orgId));
    const revoked = await this.revokeOrgAccess(orgId, step);
    if (failed.length)
      throw new Error(`Org deactivation incomplete: ${failed.join(', ')}`);
    await getOrgEraseRepository()?.markDeactivated(orgId, new Date());
    this.deps.logger.info('Deleted org deactivated', { orgId, ...revoked });
    return revoked;
  }

  async revokeOrgAccess(
    orgId: string,
    step: (name: string, run: () => Promise<unknown>) => Promise<void> = (
      _,
      run,
    ) => run().then(() => undefined),
  ): Promise<{ apps: number; users: number }> {
    const tokens = getOAuthTokenRepository();
    const apps = getOAuthAppRepository();
    let appCount = 0;
    // The org's own apps; the instance clients other organisations use stay (see the org-erase repository).
    await step('apps', async () => {
      for (let skip = 0; ; skip += APP_PAGE) {
        const { rows } = await apps.listInOrg(orgId, { skip, limit: APP_PAGE });
        for (const app of rows) {
          if (app.isDynamic || app.clientId === FIRST_PARTY_DEVICE_CLIENT_ID)
            continue;
          // Suspended before its tokens go, so the client can mint no new one (the token endpoints check the status).
          if (app.status === OAuthAppStatus.ACTIVE)
            await step(`suspend ${app.clientId}`, () =>
              apps.updateOwned(
                orgId,
                app.createdBy,
                app._id,
                { status: OAuthAppStatus.SUSPENDED },
                { ignoreStale: true },
              ),
            );
          await step(`app ${app.clientId}`, () =>
            tokens.revokeAllForClient(app.clientId),
          );
          appCount += 1;
        }
        if (rows.length < APP_PAGE) break;
      }
      // Push clients are in no list of apps.
      for (const clientId of await apps.listIngestClientIds(orgId)) {
        await step(`push client ${clientId}`, async () => {
          await apps.softDeleteIngestClient(orgId, clientId, null);
          await tokens.revokeAllForClient(clientId);
        });
        appCount += 1;
      }
    });
    let userIds: string[] = [];
    await step('users', async () => {
      userIds = await getUserRepository().listIdsInOrg(orgId);
    });
    for (const userId of userIds) {
      await step(`user ${userId}`, async () => {
        await tokens.revokeAllForUser(userId);
        await tokens.revokeAgentRegistrationsForUser(userId);
        await tokens.deleteUnusedCodesForUser(userId);
        // Apps whose client-credentials tokens act as this account: no new token is issued for them either.
        // No acting user deleted them, so no deletedBy.
        await apps.softDeleteActingAsCreator(orgId, userId, null);
      });
    }
    await step('delegations', async () => {
      const delegation = getDelegationRepository();
      for (const account of await getUserRepository().listServiceAccounts(
        orgId,
      )) {
        await step(`delegations ${account._id}`, () =>
          delegation.revokeAllFor(orgId, account._id),
        );
      }
    });
    return { apps: appCount, users: userIds.length };
  }
}

let installed: OrgLifecycleService | null = null;

/** Called once at boot, when the schedules can be reached; tests install their own. */
export const installOrgLifecycleService = (
  service: OrgLifecycleService | null,
): void => {
  installed = service;
};

/** Null until boot installed it. */
export const orgLifecycleService = (): OrgLifecycleService | null => installed;
