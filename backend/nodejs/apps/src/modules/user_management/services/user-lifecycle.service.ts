import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getDelegationRepository } from '../../../libs/repositories/delegation';
import { getOAuthAppRepository } from '../../../libs/repositories/oauth-app';
import {
  getOAuthTokenRepository,
  OWNER_REMOVED,
} from '../../../libs/repositories/oauth-token';
import {
  getProjectRepository,
  type ProjectDto,
} from '../../../libs/repositories/project';
import { getSessionFamilyRepository } from '../../../libs/repositories/session-family';
import {
  getUserRepository,
  type UserPurgeState,
} from '../../../libs/repositories/user';
import { Logger } from '../../../libs/services/logger.service';
import { resolveOAuthTokenService } from '../../../libs/services/oauth-token-service.provider';
import { ProjectService } from '../../projects/services/project.service';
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
  if (actorUserId && admins.some((a) => a._id === actorUserId))
    return actorUserId;
  const time = (d?: Date): number => (d ? new Date(d).getTime() : 0);
  admins.sort(
    (a, b) =>
      time(a.createdAt) - time(b.createdAt) || a._id.localeCompare(b._id),
  );
  return admins[0] ? admins[0]._id : null;
}

/**
 * Ends every way the person could still act: their sign-ins (refresh-token families), their tokens under every client
 * (personal access tokens included), agent registrations, unused authorization codes, the tokens of apps acting as
 * them, and the grants that let a service account act as them.
 */
export async function revokeUserAccess(
  orgId: string,
  userId: string,
): Promise<void> {
  await revokeUserSessions(orgId, userId, 'user_removed');
  // Through the repository, not OAuthTokenService: that service is registered only once the OAuth provider is up,
  // and a removal must not go through without this.
  const tokens = getOAuthTokenRepository();
  await tokens.revokeAllForUser(userId, OWNER_REMOVED);
  await tokens.revokeAgentRegistrationsForUser(userId);
  await tokens.deleteUnusedCodesForUser(userId);

  const actingAsUser =
    await getOAuthAppRepository().listClientIdsActingAsCreator(orgId, userId);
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

/** Ends every sign-in of the person: a refresh token of an ended family is refused. */
export async function revokeUserSessions(
  orgId: string,
  userId: string,
  reason: 'user_removed' | 'user_deactivated',
): Promise<number> {
  return getSessionFamilyRepository().revokeForUser(
    orgId,
    userId,
    reason,
    new Date(),
  );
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

/**
 * The person's live projects become the heir's (only those of `onlyIds` when given); returns their ids. No transfer
 * starts once `signal` has aborted. A chat of theirs in a project nobody else can open is made private first: afterwards
 * the project is the heir's and no longer tells, neither to a removal that is repeated nor to the purge.
 */
export async function transferProjects(
  orgId: string,
  userId: string,
  heirUserId: string,
  onlyIds?: string[],
  signal?: AbortSignal,
): Promise<string[]> {
  if (onlyIds?.length === 0) return [];
  const alone = (await ownedProjects(orgId, userId))
    .filter((p) => !isSharedProject(p) && (!onlyIds || onlyIds.includes(p._id)))
    .map((p) => p._id);
  signal?.throwIfAborted();
  if (alone.length > 0)
    await getConversationRepository().closeToProjects(orgId, userId, alone);
  signal?.throwIfAborted();
  return getProjectRepository().transferOwner(
    orgId,
    userId,
    heirUserId,
    onlyIds,
    signal,
  );
}

const PROJECT_PAGE = 200;

/** The person's own live projects, archived ones too. */
export async function ownedProjects(
  orgId: string,
  userId: string,
): Promise<ProjectDto[]> {
  const out: ProjectDto[] = [];
  for (let skip = 0; ; skip += PROJECT_PAGE) {
    const { rows } = await getProjectRepository().list(orgId, userId, {
      scope: 'mine',
      includeArchived: true,
      teamIds: [],
      skip,
      limit: PROJECT_PAGE,
    });
    out.push(...rows);
    if (rows.length < PROJECT_PAGE) return out;
  }
}

/** Someone besides the owner reaches it: it is org-wide or has a member (the owner is never a member row). */
export const isSharedProject = (
  p: Pick<ProjectDto, 'visibility' | 'members'>,
): boolean => p.visibility === 'org' || p.members.length > 0;

/**
 * A delete with `deleteData`, at the purge: the shared projects the person still owns go to the heir, the private
 * ones are deleted (their chats with them; the project purge takes them after its grace window). A chat of the person
 * that passed to someone else is taken out of such a project first, for the people it is shared with. Returns the counts.
 * Once `signal` aborts no further project write starts.
 */
export async function settleProjectsForDataDelete(
  orgId: string,
  userId: string,
  heirUserId: string,
  signal?: AbortSignal,
): Promise<{ transferred: number; deleted: number }> {
  const owned = await ownedProjects(orgId, userId);
  const shared = owned.filter(isSharedProject).map((p) => p._id);
  signal?.throwIfAborted();
  const transferred = await transferProjects(
    orgId,
    userId,
    heirUserId,
    shared,
    signal,
  );
  let deleted = 0;
  for (const p of owned.filter((x) => !isSharedProject(x))) {
    signal?.throwIfAborted();
    await getConversationRepository().unlinkTakenFrom(orgId, userId, p._id);
    signal?.throwIfAborted();
    if (await ProjectService.markDeletedFor(orgId, p._id, userId)) deleted += 1;
  }
  return { transferred: transferred.length, deleted };
}

/**
 * The shared part of removing a person. `suspend` only revokes access; `delete` also picks the heir and hands the
 * person's OAuth apps and projects over to them (with `deleteData`, only the projects someone else reaches: the rest
 * wait for the purge, which deletes them). Returns the heir (always null for `suspend`) and the projects it took, for
 * `markDeleted` to keep until a restore or the purge.
 */
export async function deactivateUser(
  orgId: string,
  userId: string,
  opts: {
    actorUserId: string | null;
    reason: 'delete' | 'suspend';
    deleteData?: boolean;
  },
): Promise<{ heirUserId: string | null; handedOverProjects: string[] }> {
  // As the org it names: a sandbox claim or a directory-sync timer calls it with none bound, and the stores read it there.
  return forEnumeratedOrg(orgId, 'user.removal', () =>
    removeAsOrg(orgId, userId, opts),
  );
}

async function removeAsOrg(
  orgId: string,
  userId: string,
  opts: Parameters<typeof deactivateUser>[2],
): Promise<{ heirUserId: string | null; handedOverProjects: string[] }> {
  await revokeUserAccess(orgId, userId);
  if (opts.reason === 'suspend')
    return { heirUserId: null, handedOverProjects: [] };
  const heirUserId = await pickHeir(orgId, userId, opts.actorUserId);
  await handOverUserApps(orgId, userId, heirUserId);
  const onlyIds = opts.deleteData
    ? (await ownedProjects(orgId, userId))
        .filter(isSharedProject)
        .map((p) => p._id)
    : undefined;
  const handedOverProjects = heirUserId
    ? await transferProjects(orgId, userId, heirUserId, onlyIds)
    : [];
  return { heirUserId, handedOverProjects };
}

/**
 * A restore inside the grace window: the projects the delete handed to the heir come back while the heir still owns
 * them and they are live. `purge` is the removed account's, read before the restore cleared it. Returns their ids.
 * shortcut: a project's update time also moves with chat activity, so it is not compared; a project the heir edited
 * comes back too. Record a content version on projects if that matters.
 */
export async function giveBackProjects(
  orgId: string,
  userId: string,
  purge: UserPurgeState | undefined,
): Promise<string[]> {
  const ids = purge?.handedOverProjects ?? [];
  if (!purge?.heirUserId || ids.length === 0) return [];
  return getProjectRepository().transferOwner(
    orgId,
    purge.heirUserId,
    userId,
    ids,
  );
}

/**
 * A removal that failed after the projects had moved: while the account is still there they are its own again. Kept by
 * the heir, a second try would find nothing to hand over, and a later restore nothing to give back. Never throws: the
 * caller is answering the failure that came first.
 */
export async function undoHandOver(
  orgId: string,
  userId: string,
  handOver: Awaited<ReturnType<typeof deactivateUser>>,
): Promise<void> {
  const { heirUserId, ...moved } = handOver;
  if (!heirUserId || moved.handedOverProjects.length === 0) return;
  try {
    const user = await getUserRepository().getAny(orgId, userId);
    if (!user || user.isDeleted) return;
    await giveBackProjects(orgId, userId, { ...moved, heirUserId });
  } catch (error) {
    Logger.getInstance().error('Projects of a failed removal not given back', {
      orgId,
      userId,
      heirUserId,
      projectIds: moved.handedOverProjects,
      error,
    });
  }
}

/** The `userDeleted` event of a removal; the connectors service runs its own steps by `reason`. */
export function userDeletedEvent(
  user: { orgId: unknown; _id: unknown; email: string },
  reason: NonNullable<UserDeletedEvent['reason']>,
  extra: {
    heirUserId?: string | null;
    deletedAt?: number;
    deleteData?: boolean;
  } = {},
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
    },
  };
}
