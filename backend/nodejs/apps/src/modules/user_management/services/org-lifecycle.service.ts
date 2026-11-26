/**
 * What a deleted organisation loses at once, before its grace window ends: its connectors' schedules, and every token,
 * personal access token, OAuth app and delegation through which anything could still act for it. Every step can run
 * again: the delete runs it, and the org purge task runs it again for a deleted organisation it has not completed for.
 */
import type { Logger } from '../../../libs/services/logger.service';
import { getOAuthTokenRepository } from '../../../libs/repositories/oauth-token';
import { getOAuthAppRepository } from '../../../libs/repositories/oauth-app';
import { getDelegationRepository } from '../../../libs/repositories/delegation';
import { getUserRepository } from '../../../libs/repositories/user';
import { getOrgEraseRepository } from '../../../libs/repositories/org-erase';
import type { OrgEraseHooks } from '../../../libs/services/org-erase/hooks';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../oauth_provider/constants/constants';

const APP_PAGE = 200;
export const ORG_DELETE_ACTOR = 'system:orgDeleted';

export interface OrgLifecycleDeps {
  /** Removes every schedule of the organisation's connectors, interval and cron. */
  removeSchedules(orgId: string): Promise<void>;
  hooks(): OrgEraseHooks;
  logger: Logger;
}

export class OrgLifecycleService {
  constructor(private readonly deps: OrgLifecycleDeps) {}

  /** The edition's own (first: it may stop what costs), schedules, then access; marked deactivated once all succeeded. */
  async deactivate(orgId: string): Promise<{ apps: number; users: number }> {
    await this.deps.hooks().onDeactivate(orgId);
    await this.deps.removeSchedules(orgId);
    const revoked = await this.revokeOrgAccess(orgId);
    await getOrgEraseRepository()?.updateOrg(orgId, {
      set: { 'erase.deactivatedAt': new Date() },
    });
    this.deps.logger.info('Deleted org deactivated', { orgId, ...revoked });
    return revoked;
  }

  async revokeOrgAccess(orgId: string): Promise<{ apps: number; users: number }> {
    const tokens = getOAuthTokenRepository();
    const apps = getOAuthAppRepository();
    let appCount = 0;
    // The org's own apps; the instance clients other organisations use stay (see the org-erase repository).
    for (let skip = 0; ; skip += APP_PAGE) {
      const { rows } = await apps.listInOrg(orgId, { skip, limit: APP_PAGE });
      for (const app of rows) {
        if (app.isDynamic || app.clientId === FIRST_PARTY_DEVICE_CLIENT_ID)
          continue;
        await tokens.revokeAllForClient(app.clientId);
        appCount += 1;
      }
      if (rows.length < APP_PAGE) break;
    }
    const userIds = await getUserRepository().listIdsInOrg(orgId);
    for (const userId of userIds) {
      await tokens.revokeAllForUser(userId);
      await tokens.revokeAgentRegistrationsForUser(userId);
      await tokens.deleteUnusedCodesForUser(userId);
      // Apps whose client-credentials tokens act as this account: no new token is issued for them either.
      await apps.softDeleteActingAsCreator(orgId, userId, ORG_DELETE_ACTOR);
    }
    const delegation = getDelegationRepository();
    for (const account of await getUserRepository().listServiceAccounts(orgId)) {
      await delegation.revokeAllFor(orgId, account._id);
    }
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
