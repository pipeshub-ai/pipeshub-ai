import { getDelegationRepository } from '../../../libs/repositories/delegation';
import { getOAuthAppRepository } from '../../../libs/repositories/oauth-app';
import { getOAuthTokenRepository } from '../../../libs/repositories/oauth-token';
import { getProjectRepository } from '../../../libs/repositories/project';
import { getUserRepository } from '../../../libs/repositories/user';
import { Logger } from '../../../libs/services/logger.service';
import { resolveOAuthTokenService } from '../../../libs/services/oauth-token-service.provider';
import {
  EventType,
  type Event,
  type UserDeletedEvent,
} from './entity_events.service';

/**
 * The steps every way of removing a person shares (an admin delete, a provisioning suspend or removal). Each can run
 * again: revoking what is revoked, or moving what has moved, changes nothing.
 */

/**
 * Who takes over what a removed person owned: the acting admin while they are a live admin of the org, else the org's
 * earliest live admin; never the person. Null when the org has no other admin.
 */
export async function pickHeir(
  orgId: string,
  userId: string,
  actorUserId: string | null,
): Promise<string | null> {
  const users = getUserRepository();
  const adminIds = (await users.listAdminIds(orgId)).filter(
    (id) => id !== userId,
  );
  if (adminIds.length === 0) return null;
  const admins = (await users.listLiveByIds(orgId, adminIds)).filter(
    (a) => !a.isDisabled,
  );
  if (actorUserId && admins.some((a) => String(a._id) === actorUserId))
    return actorUserId;
  const time = (d?: Date): number => (d ? new Date(d).getTime() : 0);
  admins.sort(
    (a, b) =>
      time(a.createdAt) - time(b.createdAt) ||
      String(a._id).localeCompare(String(b._id)),
  );
  return admins[0] ? String(admins[0]._id) : null;
}

/**
 * Ends every way the person could still act: their tokens under every client (personal access tokens included),
 * agent registrations, unused authorization codes, the tokens of apps acting as them, and the grants that let a
 * service account act as them.
 */
export async function revokeUserAccess(
  orgId: string,
  userId: string,
): Promise<void> {
  // Through the repository, not OAuthTokenService: that service is registered only once the OAuth provider is up,
  // and a removal must not go through without this.
  const tokens = getOAuthTokenRepository();
  await tokens.revokeAllForUser(userId);
  await tokens.revokeAgentRegistrationsForUser(userId);
  await tokens.deleteUnusedCodesForUser(userId);

  const actingAsUser = await getOAuthAppRepository().listClientIdsActingAsCreator(
    orgId,
    userId,
  );
  const oauthTokenService = resolveOAuthTokenService();
  if (oauthTokenService) {
    for (const clientId of actingAsUser) {
      if (!clientId) continue;
      try {
        await oauthTokenService.revokeAllTokensForApp(clientId);
      } catch (error) {
        Logger.getInstance().error(
          'Failed to revoke OAuth tokens when removing a user',
          { clientId, error },
        );
      }
    }
  }
  await getDelegationRepository().revokeAllForSubject(orgId, userId);
}

/**
 * The OAuth apps the person registered move to the heir, so colleagues who connected through one keep working. An app
 * whose own `client_credentials` tokens act as the person is deleted instead: handing it over would make those tokens
 * act as the heir.
 */
export async function handOverUserApps(
  orgId: string,
  userId: string,
  heirUserId: string | null,
): Promise<void> {
  const apps = getOAuthAppRepository();
  await apps.softDeleteActingAsCreator(orgId, userId, heirUserId ?? userId);
  if (heirUserId) await apps.transferCreatedBy(orgId, userId, heirUserId);
}

/** The person's live projects become the heir's; returns how many. */
export async function transferProjects(
  orgId: string,
  userId: string,
  heirUserId: string,
): Promise<number> {
  return (await getProjectRepository().transferOwner(orgId, userId, heirUserId))
    .length;
}

/**
 * The shared part of removing a person. `suspend` only revokes access; `delete` also picks the heir and hands the
 * person's OAuth apps and projects over to them. Returns the heir (always null for `suspend`).
 */
export async function deactivateUser(
  orgId: string,
  userId: string,
  opts: { actorUserId: string | null; reason: 'delete' | 'suspend' },
): Promise<{ heirUserId: string | null }> {
  await revokeUserAccess(orgId, userId);
  if (opts.reason === 'suspend') return { heirUserId: null };
  const heirUserId = await pickHeir(orgId, userId, opts.actorUserId);
  await handOverUserApps(orgId, userId, heirUserId);
  if (heirUserId) await transferProjects(orgId, userId, heirUserId);
  return { heirUserId };
}

/** The `userDeleted` event of a removal; the connectors service runs its own steps by `reason`. */
export function userDeletedEvent(
  user: { orgId: unknown; _id: unknown; email: string },
  reason: NonNullable<UserDeletedEvent['reason']>,
  extra: { heirUserId?: string | null; deletedAt?: number } = {},
): Event {
  return {
    eventType: EventType.DeleteUserEvent,
    timestamp: Date.now(),
    payload: {
      orgId: String(user.orgId),
      userId: String(user._id),
      email: user.email,
      reason,
      ...extra,
    } as UserDeletedEvent,
  };
}
