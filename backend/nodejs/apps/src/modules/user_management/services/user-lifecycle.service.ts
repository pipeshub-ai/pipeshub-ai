import { isDeepStrictEqual } from 'node:util';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { withCause } from '../../../libs/errors/base.error';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import {
  getDashboardRepository,
  type HandedOver,
} from '../../../libs/repositories/dashboard';
import { getDelegationRepository } from '../../../libs/repositories/delegation';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { getGroupRepository } from '../../../libs/repositories/group';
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
import type { Tx } from '../../../libs/repositories/uow';
import {
  getUserRepository,
  type HeirProjectRole,
  type UserDto,
  type UserPurgeState,
} from '../../../libs/repositories/user';
import { audit } from '../../../libs/services/audit';
import { Logger } from '../../../libs/services/logger.service';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import { resolveOAuthTokenService } from '../../../libs/services/oauth-token-service.provider';
import { configCipher } from '../../../libs/secrets/configCipher';
import { generateClientSecret } from '../../oauth_provider/utils/client-secret';
import { markAccess } from '../../projects/services/project-access-mark';
import { ProjectService } from '../../projects/services/project.service';
import {
  EventType,
  type Event,
  type ProjectCollection,
  type ReturnedCollection,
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
  await rotateCreatorClientSecrets(orgId, userId);
}

/**
 * Makes the client secret the person holds useless on every `client_credentials` app they created, one acting as a
 * service account too: the app gets a secret nobody has and loses its tokens. Whoever manages the app afterwards
 * regenerates the secret to use it again. Every app is tried; a secret that could not be replaced fails the call.
 */
export async function rotateCreatorClientSecrets(
  orgId: string,
  userId: string,
): Promise<void> {
  const repo = getOAuthAppRepository();
  const apps = await repo.listClientCredentialsAppsCreatedBy(orgId, userId);
  const oauthTokenService = resolveOAuthTokenService();
  let failed: unknown;
  for (const { _id, clientId } of apps) {
    try {
      // The secret first: no token is issued for the old one once it is gone.
      await repo.updateOwned(orgId, userId, _id, {
        clientSecretEncrypted: configCipher().encrypt(generateClientSecret()),
      });
    } catch (error) {
      failed ??= error;
      Logger.getInstance().error(
        "Failed to replace the client secret of a removed or deactivated user's app",
        { clientId, error },
      );
      continue;
    }
    try {
      await oauthTokenService?.revokeAllTokensForApp(clientId);
    } catch (error) {
      Logger.getInstance().error(
        "Failed to revoke OAuth tokens of a removed or deactivated user's app",
        { clientId, error },
      );
    }
  }
  if (failed !== undefined) throw failed as Error;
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
 * act as the heir. The secrets the person holds are replaced before anything moves: one that stays would keep working
 * after the app is no longer listed as theirs.
 */
export async function handOverUserApps(
  orgId: string,
  userId: string,
  heirUserId: string | null,
): Promise<void> {
  const apps = getOAuthAppRepository();
  await rotateCreatorClientSecrets(orgId, userId);
  await apps.softDeleteActingAsCreator(orgId, userId, heirUserId ?? userId);
  if (heirUserId) await apps.transferCreatedBy(orgId, userId, heirUserId);
}

/**
 * Before projects of `ownerId` get another owner: a check of their files that read them with this one ends first, as it
 * would take what the new owner is given, and one after the change closes what this owner keeps. Outside a transaction,
 * which would conflict with it.
 */
async function noteOwnerChange(
  orgId: string,
  ownerId: string,
  ids: string[],
  signal?: AbortSignal,
): Promise<void> {
  if (ids.length === 0) return;
  for (const p of await getProjectRepository().listWithLinkedKb(orgId, ids)) {
    if (p.userId !== ownerId) continue;
    signal?.throwIfAborted();
    await markAccess(p._id);
  }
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
  tx?: Tx,
  onMemberDropped?: (projectId: string, role: HeirProjectRole['role']) => void,
): Promise<string[]> {
  if (onlyIds?.length === 0) return [];
  const moving = (await ownedProjects(orgId, userId)).filter(
    (p) => !onlyIds || onlyIds.includes(p._id),
  );
  const alone = moving.filter((p) => !isSharedProject(p)).map((p) => p._id);
  signal?.throwIfAborted();
  if (alone.length > 0)
    await getConversationRepository().closeToProjects(orgId, userId, alone, tx);
  if (!tx)
    await noteOwnerChange(
      orgId,
      userId,
      moving.map((p) => p._id),
      signal,
    );
  signal?.throwIfAborted();
  return getProjectRepository().transferOwner(
    orgId,
    userId,
    heirUserId,
    onlyIds,
    signal,
    tx,
    onMemberDropped,
  );
}

/** For `holdRemoved`: null for a person removed before the time was kept. */
export const removedAt = (deletedAt: Date | undefined): Date | null =>
  deletedAt ? new Date(deletedAt) : null;

/** The account was restored, or its erasure began, while a removal step ran: nothing more is taken from it. */
class RemovedNoLongerError extends Error {}

/**
 * Hands the planned projects of a removed account to its heir while they are an active admin and the account is still
 * removed. In one transaction, so a demotion of the heir and a restore of the account wait for the move, or come first.
 * Then nothing moves: without the heir this fails and the next delete picks another one. On a standalone MongoDB, which
 * has no transactions, a change between the checks and the move is not seen.
 */
export async function handOverProjects(
  removed: UserDto,
  rsAvailable: boolean,
): Promise<string[]> {
  const { orgId, _id: userId, purge } = removed;
  const ids = purge?.handedOverProjects ?? [];
  const heirUserId = purge?.heirUserId;
  if (!heirUserId || ids.length === 0) return [];
  const users = getUserRepository();
  // Those stored by now move too: another delete may have added some since the account was read.
  const before = (await users.getAny(orgId, userId))?.purge;
  const noted = union(before?.handedOverProjects ?? [], ids);
  await noteOwnerChange(orgId, userId, noted);
  const moved = await createUnitOfWork(rsAvailable).run(async (tx) => {
    if (!(await users.holdLiveAdmin(orgId, heirUserId, tx))) return 'no heir';
    const stored = await holdPurgeState(removed, tx);
    if (!stored) return 'not removed';
    // Another delete chose another admin meanwhile.
    if (stored.heirUserId !== heirUserId) return 'no heir';
    // Added to what is stored now, not written over it: another delete may have moved or added some since.
    const known = stored.handedOverProjects ?? [];
    if (!known.every((id) => noted.includes(id))) return 'more to note';
    const planned = [
      ...(stored.heirProjectRoles ?? []),
      ...(purge.heirProjectRoles ?? []).filter(
        (r) => !known.includes(r.projectId),
      ),
    ];
    const next = {
      ...stored,
      handedOverProjects: union(known, ids),
      heirProjectRoles: planned,
    };
    await keepPurgeState(removed, next, tx);
    const dropped: HeirProjectRole[] = [];
    const now = await transferProjects(
      orgId,
      userId,
      heirUserId,
      next.handedOverProjects,
      undefined,
      tx,
      (projectId, role) => dropped.push({ projectId, role }),
    );
    // The roles of the move itself, not of the plan: a member who left in between is not put back by a restore.
    const roles = [
      ...planned.filter((r) => !now.includes(r.projectId)),
      ...dropped,
    ];
    if (!isDeepStrictEqual(new Set(roles), new Set(planned)))
      await keepPurgeState(removed, { ...next, heirProjectRoles: roles }, tx);
    return now;
  });
  if (moved === 'not removed') throw new RemovedNoLongerError();
  // Another delete added some between the note and the lock: nothing has moved, and they are noted first.
  if (moved === 'more to note') return handOverProjects(removed, rsAvailable);
  if (moved === 'no heir')
    throw new Error('The admin who takes the projects over is one no longer');
  return moved;
}

/** The dashboards of a person that somebody reads who is still there: one shared only with people who have left is private. */
export async function readByTheLiving(
  orgId: string,
  userId: string,
): Promise<{ readBy: string[] }> {
  const readers = await getDashboardRepository().readersOf(orgId, userId);
  const living =
    readers.length === 0
      ? []
      : await getUserRepository().listLiveByIds(orgId, readers);
  return { readBy: living.map((u) => u._id) };
}

/**
 * Hands the dashboards of a removed account to its heir, under the same two locks as the projects: private ones as well,
 * unless the person's data is to be deleted, when they wait for the purge. Nothing of it is stored with the account: each
 * dashboard remembers whose it was, so a restore finds it with whoever has it by then.
 */
export async function handOverDashboards(
  removed: UserDto,
  rsAvailable: boolean,
): Promise<number> {
  const { orgId, _id: userId, purge } = removed;
  const heirUserId = purge?.heirUserId;
  if (!heirUserId) return 0;
  const dashboards = getDashboardRepository();
  const { total } = await dashboards.list(
    { orgId, userId },
    { skip: 0, limit: 1 },
  );
  if (total === 0) return 0;
  const shared = await readByTheLiving(orgId, userId);
  return moveDashboards('dashboard.hand_over', userId, () =>
    whileAdmin(orgId, heirUserId, rsAvailable, async (tx) => {
      const stored = await holdPurgeState(removed, tx);
      if (!stored) throw new RemovedNoLongerError();
      return dashboards.handOver(
        orgId,
        userId,
        heirUserId,
        stored.deleteData ? shared : 'all',
        tx,
      );
    }),
  );
}

/**
 * One step of handing the dashboards of a person to their heir, who is an active admin while it is written; it fails when they
 * are one no longer, and whoever asks again picks another. The answer is that of `DashboardRepository.handOver`.
 */
export const handOverDashboardStep = (
  orgId: string,
  userId: string,
  heirUserId: string,
  which: HandedOver,
): Promise<number> =>
  whileAdmin(orgId, heirUserId, isReplicaSet(), (tx) =>
    getDashboardRepository().handOver(orgId, userId, heirUserId, which, tx),
  );

/**
 * Runs `write` while the account is an active admin. A demotion waits for its commit; where nothing commits together (a
 * standalone MongoDB), it waits for the lease, which every demotion takes there.
 */
async function whileAdmin<T>(
  orgId: string,
  adminId: string,
  rsAvailable: boolean,
  write: (tx: Tx) => Promise<T>,
): Promise<T> {
  const users = getUserRepository();
  const run = (confirm?: () => Promise<boolean>): Promise<T> =>
    createUnitOfWork(rsAvailable).run(async (tx) => {
      if (!(await users.holdLiveAdmin(orgId, adminId, tx)))
        throw new Error(
          'The admin who takes the dashboards over is one no longer',
        );
      if (confirm && !(await confirm()))
        throw new Error('The admins of the organisation are being changed');
      return write(tx);
    });
  return unitsAreAtomic(rsAvailable)
    ? run()
    : users.withAdminLease(orgId, (lease) => run(() => lease.confirm()));
}

/**
 * Takes one step after another until none is left, each committed by itself and safe to stop after. One audit line then says how
 * many moved, also when a step fails. `userId` had them, or has them again; none is named, for a person may have many.
 */
async function moveDashboards(
  event: string,
  userId: string,
  step: () => Promise<number>,
): Promise<number> {
  let count = 0;
  try {
    for (let n = await step(); n > 0; n = await step()) count += n;
  } finally {
    if (count > 0)
      audit(event, {
        target: userId,
        targetIsUser: true,
        outcome: 'success',
        count,
      });
  }
  return count;
}

/**
 * Takes a removed account out of its groups, in one transaction with the check that it is still removed: an invite that
 * restores it waits, or comes first and the groups it adds stay. A standalone MongoDB has no transactions, as above.
 */
export async function leaveGroups(
  { orgId, _id: userId, deletedAt }: UserDto,
  rsAvailable: boolean,
): Promise<void> {
  const left = await createUnitOfWork(rsAvailable).run(async (tx) => {
    const removed = await getUserRepository().holdRemoved(
      orgId,
      userId,
      removedAt(deletedAt),
      tx,
    );
    if (removed)
      await getGroupRepository().removeFromAll(orgId, userId, undefined, tx);
    return removed;
  });
  if (!left) throw new RemovedNoLongerError();
}

/**
 * Before an account a delete removed comes back: its groups, tokens and password end again, as a delete that stopped may
 * not have come to them. The project memberships stay, with the projects' own lists. `account` is as it was read; one
 * that is live by now is left alone. Any failure keeps the account from coming back. When another invite restores it
 * while this one runs, a password the person saved since stays: only the one found before the look at the account goes.
 */
export async function endEarlierAccess(
  account: UserDto,
  rsAvailable: boolean,
): Promise<void> {
  if (!removedByDelete(account)) return;
  const { orgId, _id: userId, email } = account;
  const credentials = getCredentialRepository();
  const earlier = await credentials.storedPasswordHash(userId, orgId, email);
  const now = await getUserRepository().getAny(orgId, userId);
  if (!now?.isDeleted) return;
  await leaveGroups(now, rsAvailable);
  await revokeUserAccess(orgId, userId);
  if (earlier) await credentials.clearPassword(userId, email, earlier);
}

/**
 * Clears the password of an account that is still removed. Read before the look at the account: one the person saved
 * after a restore is another, and stays.
 */
export async function clearEarlierPassword({
  orgId,
  _id: userId,
  email,
}: UserDto): Promise<void> {
  const credentials = getCredentialRepository();
  const earlier = await credentials.storedPasswordHash(userId, orgId, email);
  const now = await getUserRepository().getAny(orgId, userId);
  if (!now?.isDeleted) throw new RemovedNoLongerError();
  if (earlier) await credentials.clearPassword(userId, email, earlier);
}

/** Takes a removed account out of its projects, in one transaction with the check that it is still removed, as above. */
export async function leaveProjects(
  { orgId, _id: userId, deletedAt }: UserDto,
  rsAvailable: boolean,
): Promise<void> {
  await ProjectService.removeUserFromAllProjects(orgId, userId, (removal) =>
    createUnitOfWork(rsAvailable).run(async (tx) => {
      const removed = await getUserRepository().holdRemoved(
        orgId,
        userId,
        removedAt(deletedAt),
        tx,
      );
      if (!removed) throw new RemovedNoLongerError();
      return removal(tx);
    }),
  );
}

const union = (a: string[], b: string[]): string[] => [
  ...new Set([...a, ...b]),
];

/** What a restore reads, as it is stored now, held until `tx` ends; null once the account is restored or being erased. */
const holdPurgeState = async (
  { orgId, _id: userId, deletedAt }: UserDto,
  tx?: Tx,
): Promise<UserPurgeState | null> => {
  const stored = await getUserRepository().holdRemoved(
    orgId,
    userId,
    removedAt(deletedAt),
    tx,
  );
  return stored?.requestedAt === undefined ? stored : null;
};

/** Stores what a restore reads while the account is still removed and its erasure has not begun; false otherwise. */
const keepPurgeState = (
  { orgId, _id: userId, deletedAt }: UserDto,
  purge: UserPurgeState,
  tx?: Tx,
): Promise<boolean> =>
  getUserRepository().setPurgeState(
    orgId,
    userId,
    removedAt(deletedAt),
    purge,
    tx,
    { whileRequestedAt: null },
  );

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

interface Removal {
  heirUserId: string | null;
  handedOverProjects: string[];
  heirProjectRoles: HeirProjectRole[];
}

/**
 * The shared part of removing a person. `suspend` only revokes access; `delete` also picks the heir and hands the
 * person's OAuth apps and projects over to them (with `deleteData`, only the projects someone else reaches: the rest
 * wait for the purge, which deletes them). Returns the heir (always null for `suspend`), the projects it took and the
 * roles the heir had in them as a member, for `markDeleted` to keep until a restore or the purge.
 */
export async function deactivateUser(
  orgId: string,
  userId: string,
  opts: {
    actorUserId: string | null;
    reason: 'delete' | 'suspend';
    deleteData?: boolean;
  },
): Promise<Removal> {
  // As the org it names: a sandbox claim or a directory-sync timer calls it with none bound, and the stores read it there.
  return forEnumeratedOrg(orgId, 'user.removal', () =>
    removeAsOrg(orgId, userId, opts),
  );
}

async function removeAsOrg(
  orgId: string,
  userId: string,
  opts: Parameters<typeof deactivateUser>[2],
): Promise<Removal> {
  await revokeUserAccess(orgId, userId);
  if (opts.reason === 'suspend')
    return { heirUserId: null, handedOverProjects: [], heirProjectRoles: [] };
  const plan = await planHandOver(orgId, userId, opts);
  await handOverUserApps(orgId, userId, plan.heirUserId);
  if (plan.heirUserId === null) return plan;
  // From the move itself: a member who left just before it is not put back by a restore.
  const heirProjectRoles: HeirProjectRole[] = [];
  const handedOverProjects = await transferProjects(
    orgId,
    userId,
    plan.heirUserId,
    opts.deleteData ? plan.handedOverProjects : undefined,
    undefined,
    undefined,
    (projectId, role) => heirProjectRoles.push({ projectId, role }),
  );
  const { heirUserId } = plan;
  const which = opts.deleteData ? await readByTheLiving(orgId, userId) : 'all';
  await moveDashboards('dashboard.hand_over', userId, () =>
    handOverDashboardStep(orgId, userId, heirUserId, which),
  );
  return { ...plan, handedOverProjects, heirProjectRoles };
}

/** What a delete will hand over and to whom, for `markDeleted` to keep. Only reads. */
export async function planHandOver(
  orgId: string,
  userId: string,
  opts: { actorUserId: string | null; deleteData?: boolean },
): Promise<Removal> {
  const heirUserId = await pickHeir(orgId, userId, opts.actorUserId);
  // Read before the move, which drops the new owner's member row.
  const owned = heirUserId
    ? (await ownedProjects(orgId, userId)).filter(
        (p) => !opts.deleteData || isSharedProject(p),
      )
    : [];
  return {
    heirUserId,
    handedOverProjects: owned.map((p) => p._id),
    heirProjectRoles: rolesOf(owned, heirUserId),
  };
}

const rolesOf = (
  projects: ProjectDto[],
  userId: string | null,
): HeirProjectRole[] =>
  projects.flatMap((p) => {
    const role = p.members.find(
      (m) => m.principalType === 'user' && m.principalId === userId,
    )?.role;
    return role ? [{ projectId: p._id, role }] : [];
  });

/**
 * A removed account with its heir while they are still an active admin, else with the one the
 * purge would take. That one is stored only when projects are left for them: a restore looks for those with the heir.
 */
export async function withActiveHeir(
  user: UserDto,
  rsAvailable: boolean,
): Promise<UserDto> {
  const { orgId, _id: userId, purge } = user;
  const heirUserId = await pickHeir(orgId, userId, purge?.heirUserId ?? null);
  if (heirUserId === (purge?.heirUserId ?? null)) return user;
  let next: UserPurgeState = { ...purge, heirUserId: heirUserId ?? undefined };
  let ids = purge?.handedOverProjects ?? [];
  const planned = async (): Promise<ProjectDto[]> =>
    (await ownedProjects(orgId, userId)).filter((p) => ids.includes(p._id));
  let left = await planned();
  if (heirUserId && left.length > 0) {
    // As it is stored now: another delete may have moved or added some since this one read it, or chosen an admin.
    const stored = await holdPurgeState(user);
    if (!stored) throw new RemovedNoLongerError();
    ids = union(stored.handedOverProjects ?? [], ids);
    const now = { ...stored, handedOverProjects: ids };
    if (stored.heirUserId !== purge?.heirUserId)
      return withActiveHeir({ ...user, purge: now }, rsAvailable);
    left = await planned();
    if (left.length < ids.length) {
      // Some have moved and others are left: the move stopped half way (a standalone MongoDB), or one was found only
      // since. What the earlier heir got goes on with the rest: a restore looks for all of them with one heir.
      await giveBackProjects(orgId, userId, now);
      left = await planned();
    }
    next = { ...now, heirUserId, heirProjectRoles: rolesOf(left, heirUserId) };
    await createUnitOfWork(rsAvailable).run(async (tx) => {
      const held = await holdPurgeState(user, tx);
      if (!held) throw new RemovedNoLongerError();
      if (!isDeepStrictEqual(held, stored))
        throw new Error('Another delete changed what is handed over');
      await keepPurgeState(user, next, tx);
    });
  }
  // All went to the stored heir, with whom a restore looks for them: none is left to move, and that heir stays stored.
  if (left.length === 0) next.handedOverProjects = [];
  return { ...user, purge: next };
}

/**
 * A removed account with the projects it still owns added to the planned ones: one that came back to it between the plan
 * and the removal. `handOverProjects` stores them with the rest, so a restore finds them too.
 */
export async function withProjectsLeft(user: UserDto): Promise<UserDto> {
  const { orgId, _id: userId, purge } = user;
  // No admin to take them: they wait for the purge, as the planned ones would.
  if (!purge?.heirUserId) return user;
  const ids = purge.handedOverProjects ?? [];
  const more = (await ownedProjects(orgId, userId)).filter(
    (p) => !ids.includes(p._id) && (!purge.deleteData || isSharedProject(p)),
  );
  if (more.length === 0) return user;
  return {
    ...user,
    purge: {
      ...purge,
      handedOverProjects: [...ids, ...more.map((p) => p._id)],
      heirProjectRoles: [
        ...(purge.heirProjectRoles ?? []),
        ...rolesOf(more, purge.heirUserId),
      ],
    },
  };
}

/**
 * The collections of the handed-over projects, each with the project's owner: its files belong where the project is. That
 * is the heir, an earlier one, who may be no admin any more, or the person while the project did not move. The heir's are
 * named too: their files may still be with an earlier heir.
 */
export async function projectCollections(
  orgId: string,
  purge: UserPurgeState | undefined,
): Promise<{ projectCollections?: ProjectCollection[] }> {
  const ids = purge?.handedOverProjects ?? [];
  if (ids.length === 0) return {};
  const collections = (
    await getProjectRepository().listWithLinkedKb(orgId, ids)
  ).flatMap((p) =>
    p.linkedKnowledgeBaseId
      ? [{ id: p.linkedKnowledgeBaseId, ownerUserId: p.userId }]
      : [],
  );
  return collections.length > 0 ? { projectCollections: collections } : {};
}

export const REMOVAL_NOT_FINISHED =
  'The account is deleted, but part of the clean-up did not finish. Delete it again to finish.';
export const REMOVAL_RESTORED =
  'The account was restored while it was being deleted, and part of the clean-up had failed. Check what the account can still use.';

/**
 * A person a delete removed, so a repeated delete may finish the clean-up. Not one only switched off or removed another
 * way (no `deletedBy`), who may come back whole, nor one the purge has begun to erase.
 */
export const removedByDelete = (user: UserDto): boolean =>
  user.isDeleted === true &&
  Boolean(user.deletedBy) &&
  user.role === 'member' &&
  user.kind !== 'service' &&
  user.purge?.requestedAt === undefined;

export type RemovalStep = [name: string, run: () => unknown];

/**
 * What a delete does once the account is removed. Each step can run again and holds up no other; when one failed the
 * error asks for another delete, which runs them all again. Read before each: an account restored meanwhile keeps the
 * rest.
 */
export async function runRemovalSteps(
  removed: UserDto,
  steps: RemovalStep[],
): Promise<void> {
  const { orgId, _id: userId } = removed;
  // One without a time may be given one meanwhile (`stampDeletedAt`): still the same removal, and the steps go on with it.
  const same = (now: UserDto): boolean => {
    if (!now.isDeleted) return false;
    removed.deletedAt ??= now.deletedAt;
    return (
      removedAt(now.deletedAt)?.getTime() ===
      removedAt(removed.deletedAt)?.getTime()
    );
  };
  let failed: unknown;
  let message = REMOVAL_NOT_FINISHED;
  for (const [step, run] of steps) {
    try {
      const now = await getUserRepository().getAny(orgId, userId);
      if (!now || !same(now)) {
        message = REMOVAL_RESTORED;
        break;
      }
      await run();
    } catch (error) {
      if (error instanceof RemovedNoLongerError) {
        message = REMOVAL_RESTORED;
        break;
      }
      failed ??= error;
      Logger.getInstance().error('Clean-up of a deleted account failed', {
        orgId,
        userId,
        step,
        errorType: error instanceof Error ? error.name : typeof error,
      });
    }
  }
  if (failed !== undefined)
    throw markClientSafe(
      withCause(new ServiceUnavailableError(message), failed),
    );
}

/**
 * A restore inside the grace window: the projects the delete handed to the heir come back while the heir still owns
 * them and they are live, and the heir is a member again of those they were a member of. `purge` is the account's, as
 * the restore left it. Returns the collections of their files, for the restore's event, or null, moving nothing, when that
 * restore is not open any more: another run finished it, and the person may have been removed again since. One that
 * stopped half-way can run again: what counts is who owns the projects now, not what this run moved.
 * shortcut: a project's update time also moves with chat activity, so it is not compared; a project the heir edited
 * comes back too. Record a content version on projects if that matters.
 */
export async function giveBackProjects(
  orgId: string,
  userId: string,
  purge: UserPurgeState | undefined,
): Promise<ReturnedCollection[] | null> {
  const ids = purge?.handedOverProjects ?? [];
  if (!purge?.heirUserId || ids.length === 0) return [];
  const { heirUserId, heirProjectRoles, restoredAt } = purge;
  const projects = getProjectRepository();
  await noteOwnerChange(orgId, heirUserId, ids);
  // On a standalone MongoDB, which has no transactions, a removal between the check and the move is not seen.
  const open = await createUnitOfWork(isReplicaSet()).run(async (tx) => {
    if (
      restoredAt !== undefined &&
      !(await getUserRepository().holdOpenRestore(
        orgId,
        userId,
        restoredAt,
        tx,
      ))
    )
      return false;
    await projects.transferOwner(orgId, heirUserId, userId, ids, undefined, tx);
    return true;
  });
  if (!open) return null;
  if (heirProjectRoles?.length) {
    const owned = new Map(
      (await ownedProjects(orgId, userId)).map((p) => [p._id, p]),
    );
    for (const role of heirProjectRoles) {
      const project = owned.get(role.projectId);
      await giveBackHeirRole(orgId, userId, heirUserId, restoredAt, role, {
        // What the heir is there by now stays.
        isMissing:
          project !== undefined &&
          ids.includes(role.projectId) &&
          !memberKbRole(project, heirUserId),
      });
    }
  }
  // Read after the members are back: their rows say what the heir still is there.
  const linked = await projects.listWithLinkedKb(orgId, ids);
  return linked.flatMap((p) =>
    p.linkedKnowledgeBaseId && p.userId === userId
      ? [
          {
            id: p.linkedKnowledgeBaseId,
            heirRole: memberKbRole(p, heirUserId),
          },
        ]
      : [],
  );
}

/**
 * The dashboards a removal took from the person come back, also when no project did. False, moving nothing, when that
 * restore is not open any more, as in `giveBackProjects`. Can stop after any step and run again.
 * On a standalone MongoDB a new removal can come between the check and a step, which then takes what that removal handed over.
 * The check before the next step finds it, and what was taken goes to the new heir again. One that comes later still, beside
 * the purge, is the purge's to find (`passOnDashboards`).
 */
export async function giveBackDashboards(
  orgId: string,
  userId: string,
  purge: UserPurgeState | undefined,
): Promise<boolean> {
  const restoredAt = purge?.restoredAt;
  if (restoredAt === undefined) return false;
  const restore = { open: true };
  await moveDashboards('dashboard.give_back', userId, () =>
    createUnitOfWork(isReplicaSet()).run(async (tx) => {
      restore.open = await getUserRepository().holdOpenRestore(
        orgId,
        userId,
        restoredAt,
        tx,
      );
      return restore.open
        ? getDashboardRepository().giveBack(orgId, userId, tx)
        : 0;
    }),
  );
  if (!restore.open && !unitsAreAtomic(isReplicaSet())) {
    const now = await getUserRepository().getAny(orgId, userId);
    // Once its erase has begun, the purge hands on what the account has.
    if (now?.isDeleted && now.purge?.requestedAt === undefined)
      await handOverDashboards(now, false);
  }
  return restore.open;
}

/**
 * Puts the heir back on one project, once: the role leaves the open restore's list and the member is added in one unit
 * of work, and a role another run took off the list is not given. So a member the owner removes since is never put back.
 * Without transactions a run that stops between the two leaves the heir off the project: the owner can add them again,
 * whereas the other order would bring back a member the owner removed.
 */
async function giveBackHeirRole(
  orgId: string,
  userId: string,
  heirUserId: string,
  restoredAt: number | undefined,
  heirRole: HeirProjectRole,
  { isMissing }: { isMissing: boolean },
): Promise<void> {
  const { projectId, role } = heirRole;
  const users = getUserRepository();
  const projects = getProjectRepository();
  const heir = [
    { principalId: heirUserId, principalType: 'user' as const, role },
  ];
  // Still removed: its projects pass through it to another heir, and no owner is there to remove a member meanwhile.
  if (restoredAt === undefined) {
    if (isMissing)
      await projects.upsertMembers(projectId, heir, userId, {
        onlyNew: true,
        ownerUserId: userId,
      });
    return;
  }
  let taken = false as boolean;
  try {
    await createUnitOfWork(isReplicaSet()).run(async (tx) => {
      taken = await users.takeHeirProjectRole(
        orgId,
        userId,
        restoredAt,
        projectId,
        tx,
      );
      if (taken && isMissing)
        await projects.upsertMembers(projectId, heir, userId, {
          onlyNew: true,
          ownerUserId: userId,
          tx,
        });
    });
  } catch (error) {
    // Without transactions the role is off the list already. The next run may give it only when this one surely did
    // not: a project that cannot be read, or where the heir is a member, leaves it off the list.
    if (taken && !unitsAreAtomic(isReplicaSet())) {
      try {
        const now = await projects.getLive(projectId);
        if (now && !memberKbRole(now, heirUserId))
          await users.putBackHeirProjectRole(
            orgId,
            userId,
            restoredAt,
            heirRole,
          );
      } catch (failed) {
        Logger.getInstance().error(
          "The heir's earlier role in a project may not have come back; its owner can add them again",
          {
            projectId,
            heirUserId,
            role,
            error: failed instanceof Error ? failed.name : 'unknown',
          },
        );
      }
    }
    throw error;
  }
}

/** The role on the project's collection that the person's own member row gives; null without one. */
function memberKbRole(
  p: Pick<ProjectDto, 'members'>,
  userId: string,
): 'WRITER' | 'READER' | null {
  const role = p.members.find(
    (m) => m.principalType === 'user' && m.principalId === userId,
  )?.role;
  if (!role) return null;
  return role === 'editor' ? 'WRITER' : 'READER';
}

/** The `userDeleted` event of a removal; the connectors service runs its own steps by `reason`. */
export function userDeletedEvent(
  user: { orgId: unknown; _id: unknown; email: string },
  reason: NonNullable<UserDeletedEvent['reason']>,
  extra: {
    heirUserId?: string | null;
    projectCollections?: ProjectCollection[];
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
