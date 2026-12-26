import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  inDurableTransaction,
  type StoreSession,
} from '../../../libs/repositories/agent-harness/durable-transaction';
import {
  earliestActiveAdmin,
  markConversationsErased,
  ownedConversations,
  transferConversations,
  type OwnedForHandover,
} from '../../../libs/repositories/agent-harness/org-deletion';
import { createPrincipalErasureJobs } from '../../../libs/repositories/agent-harness/principal-erasure';
import { createErasureJobStore } from '../../../libs/repositories/agent-harness/session-erasure';
import {
  getUserRepository,
  type UserDto,
  type UserRepository,
} from '../../../libs/repositories/user';
import { createWorkspaceRepository } from '../../../libs/repositories/agent-harness/workspace';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getProjectRepository } from '../../../libs/repositories/project';
import { Logger } from '../../../libs/services/logger.service';
import { ERASURE_RETENTION_PRINCIPAL } from '../../agent-harness/application/session-erasure-steps';
import {
  erasureOnDelete,
  transactionsAvailable,
} from '../../agent-harness/config';
import { OwnerTransfer } from '../../agent-harness/domain/principal-erasure';
import { principalRefFor } from '../../agent-harness/domain/run-spec';
import { PrincipalErasureJobStore } from '../../agent-harness/ports/principal-erasure';
import { SessionErasureQueue } from '../../agent-harness/ports/session-erasure';
import { WorkspaceRepository } from '../../agent-harness/ports/workspace-store';
import { isSharedProject, removedAt } from './user-lifecycle.service';

/** The container token of the deletion service (absent: user deletion erases at once, as before). */
export const PRINCIPAL_DELETION = 'PrincipalDeletionService';

/** What a client reads to explain the refusal in its own words. */
export const NO_ADMIN_FOR_HANDOVER = 'owner_handover_no_admin';

/** A deleted user's shared conversations have no admin to move to: nothing is deleted. */
export class NoAdminForHandoverError extends BadRequestError {
  constructor() {
    super(
      'The account owns conversations shared with others and the organization has no other active admin to take them over.',
      { reasonCode: NO_ADMIN_FOR_HANDOVER },
    );
  }
}

/** How often an admin who stopped being one before they could be held is chosen anew. */
const ADMIN_TRIES = 5;

/**
 * The org's earliest active admin other than `except`, held until `tx` ends: a demotion or removal of them waits for the
 * hand-over, or comes first and another one is chosen. Null when there is none.
 */
async function heldAdmin(
  orgId: string,
  except: string,
  tx?: StoreSession,
): Promise<string | null> {
  for (let attempt = 0; attempt < ADMIN_TRIES; attempt += 1) {
    const admin = await earliestActiveAdmin(orgId, except, tx);
    if (admin === null) return null;
    if (await getUserRepository().holdLiveAdmin(orgId, admin, tx)) return admin;
  }
  throw new Error('The admin who takes the shared chats over kept changing');
}

/** `owner`: null while it is in the name of a removed account, the person's own included. `ownerOnly`: nobody else can open it. */
interface ProjectOfOthers {
  owner: string | null;
  ownerOnly: boolean;
}

/**
 * Whether others than `userId` can open the project (`null`: nobody can; `'alone'`: only the person, whose project it
 * is, whether or not the removal planned to hand it over: one made since goes to the heir too), and whose it is: a
 * deactivated owner's too, as the account may come back. The person's own is nobody's until it moves: its heir may be an
 * admin no longer by then, and someone else gets it.
 */
async function projectOfOthers(
  orgId: string,
  userId: string,
  projectId: string,
): Promise<ProjectOfOthers | 'alone' | null> {
  const project = await getProjectRepository().getLive(projectId);
  if (!project || project.orgId !== orgId) return null;
  const ownerOnly = !isSharedProject(project);
  if (project.userId === userId)
    return ownerOnly ? 'alone' : { owner: null, ownerOnly };
  const owner = await getUserRepository().getAny(orgId, project.userId);
  return {
    owner: owner && !owner.isDeleted ? project.userId : null,
    ownerOnly,
  };
}

/** `userId`'s own conversations, each with the project others can open it through, if any; and the projects of theirs alone. */
async function withProjects(
  orgId: string,
  userId: string,
  tx?: StoreSession,
): Promise<{
  owned: Array<OwnedForHandover & { project: ProjectOfOthers | null }>;
  alone: string[];
}> {
  const owned = await ownedConversations(orgId, userId, tx);
  const projects = new Map<string, ProjectOfOthers | 'alone' | null>();
  for (const { projectId } of owned) {
    if (projectId && !projects.has(projectId))
      projects.set(projectId, await projectOfOthers(orgId, userId, projectId));
  }
  return {
    owned: owned.map((session) => {
      const project = session.projectId
        ? (projects.get(session.projectId) ?? null)
        : null;
      return { ...session, project: project === 'alone' ? null : project };
    }),
    alone: [...projects].flatMap(([id, p]) => (p === 'alone' ? [id] : [])),
  };
}

/**
 * Who takes over each of the user's own conversations. One open to a project goes to the project's owner, who can open
 * it already; while the project has none it is `left` as it is, for no admin to get into a project they were not in.
 * One shared only with named people goes to the org's earliest active admin. The rest nobody else can open.
 * `later`: long after the removal. A project only its owner can open may have been the person's alone, handed over before
 * `transferProjects` made its chats private, so its chats are left too, but for the projects in `wasShared`. In `tx`, the
 * removal's: the conversations and the admins who get some are held until it ends. `alone`: the projects whose chats are
 * to be private before any of them moves.
 */
async function receiversOf(
  orgId: string,
  userId: string,
  {
    later = false,
    wasShared,
    tx,
  }: {
    later?: boolean;
    wasShared?: ReadonlySet<string>;
    tx?: StoreSession;
  } = {},
): Promise<{
  owned: OwnedForHandover[];
  to: Map<string, string>;
  left: Set<string>;
  alone: string[];
}> {
  const { owned, alone } = await withProjects(orgId, userId, tx);
  const toAdmin = owned.filter((s) => s.project === null && s.shared);
  const choose = tx ? heldAdmin : earliestActiveAdmin;
  const admin = toAdmin.length > 0 ? await choose(orgId, userId, tx) : null;
  if (toAdmin.length > 0 && admin === null) throw new NoAdminForHandoverError();
  const to = new Map<string, string>();
  const left = new Set<string>();
  for (const { sessionId, shared, projectId, project } of owned) {
    const unknown =
      later && project?.ownerOnly && !wasShared?.has(projectId ?? '');
    const holder = unknown ? null : project?.owner;
    const receiver = project ? holder : shared ? admin : null;
    if (receiver) to.set(sessionId, receiver);
    else if (project) left.add(sessionId);
  }
  return { owned, to, left, alone };
}

/**
 * Deleting a user or an org (CLEANUP-G1, G2): what
 * happens in the request, in one transaction; the rest is the durable job the
 * harness's retention sweeper runs.
 */
export class PrincipalDeletionService {
  constructor(
    private readonly jobs: PrincipalErasureJobStore<StoreSession> = createPrincipalErasureJobs(),
    private readonly sessions: SessionErasureQueue<StoreSession> = createErasureJobStore(),
    private readonly transaction: <T>(
      work: (tx: StoreSession) => Promise<T>,
    ) => Promise<T> = inDurableTransaction,
    private readonly workspaces: Pick<
      WorkspaceRepository<StoreSession>,
      'retireRoots'
    > = createWorkspaceRepository(),
  ) {}

  /** Throws as ``handOverUser`` would when nobody can take a conversation over, writing nothing: a delete checks this first, and
   * hands over only with the removal, so a delete that stops on the way leaves the person's conversations as they were. */
  async assertHandOverPossible(orgId: string, userId: string): Promise<void> {
    await receiversOf(orgId, userId);
  }

  /**
   * Removes the account as `markDeleted` does with `removal`, and in the same
   * transaction hands over its conversations (CLEANUP-G2): the
   * ones others can open pass on or stay (`receiversOf`), so nobody loses them;
   * the others are marked deleted and their erasure enqueued. Each moved conversation's workspace is
   * retired with it, so the new owner never reaches what the user's runs wrote
   * there; the job deletes its manifests, heads and write leases (not the
   * sealed file objects or the session's key), then opens it to them
   * empty. The job also journals each move and erases the uploads the user
   * never sent. If any of it fails, nothing is written and the delete can be
   * repeated. `onRemoved` writes what belongs with the removal in the same
   * transaction. The removed account; null, writing
   * nothing, where `markDeleted` removes none.
   */
  async handOverUser(
    orgId: string,
    userId: string,
    byUserId: string,
    removal: Parameters<UserRepository['markDeleted']>[2],
    onRemoved?: (tx: StoreSession) => Promise<void>,
  ): Promise<UserDto | null> {
    const now = await this.jobs.now();
    const by = principalRefFor(byUserId);
    // One write per kind, not per conversation: a person may own thousands, all in this one transaction.
    return this.transaction(async (tx) => {
      const removed = await getUserRepository().markDeleted(
        orgId,
        userId,
        removal,
        tx,
      );
      if (removed === null) return null;
      await onRemoved?.(tx);
      // Who is in each chat is read here: one shared a moment ago is handed over, not erased.
      const { owned, to, left, alone } = await receiversOf(orgId, userId, {
        tx,
      });
      if (left.size > 0)
        Logger.getInstance().info(
          'Conversations left with their removed owner: their project has no owner',
          { orgId, count: left.size },
        );
      const erased = owned
        .filter(({ sessionId }) => !to.has(sessionId) && !left.has(sessionId))
        .map((session) => session.sessionId);
      await closeChats(orgId, userId, alone, tx);
      const moves = await this.changeOwners(orgId, userId, to, now, tx);
      if (erased.length > 0) {
        await markConversationsErased(orgId, erased, now, tx);
        await this.sessions.enqueueMany(
          erased.map((sessionId) => ({
            orgId,
            sessionId,
            reason: 'user_delete' as const,
            by,
          })),
          tx,
        );
      }
      await this.jobs.requestUser(
        { orgId, userId, by, requestedAt: now, transfers: moves },
        tx,
      );
      return removed;
    });
  }

  /**
   * A removed person's conversations by receiver (`to`), a part at a time, each part in a transaction with the job that
   * opens the moved ones' workspaces: a repeat finds the rest. With `removedSince` each part moves only while the account
   * is still removed at that time (`holdRemoved`). `alone` as in `receiversOf`.
   */
  async passOn(
    orgId: string,
    userId: string,
    to: ReadonlyMap<string, string>,
    removedSince?: Date | null,
    alone: readonly string[] = [],
  ): Promise<void> {
    const all = [...to];
    for (let at = 0; at < all.length; at += HAND_OVER_CHUNK) {
      const part = new Map(all.slice(at, at + HAND_OVER_CHUNK));
      const now = await this.jobs.now();
      await this.transaction(async (tx) => {
        if (!(await stillRemoved(orgId, userId, removedSince, tx))) return;
        await closeChats(orgId, userId, alone, tx);
        const transfers = await this.changeOwners(orgId, userId, part, now, tx);
        if (transfers.length === 0) return;
        await this.jobs.requestUser(
          {
            orgId,
            userId,
            by: ERASURE_RETENTION_PRINCIPAL,
            requestedAt: now,
            transfers,
            // The removal decided what else of the person's goes; a tool of theirs may still serve others.
            chatsOnly: true,
          },
          tx,
        );
      });
    }
  }

  /**
   * The one place a removed person's conversations change owner where workspaces can exist: each one's workspace is
   * retired in the same transaction, so the new owner never reaches what the person's runs wrote there. The caller
   * gives the returned moves to the job, which opens the workspaces again. Only what this call moved is retired: a
   * conversation moved before is its new owner's already, and its workspace may hold what they wrote since.
   */
  private async changeOwners(
    orgId: string,
    userId: string,
    to: ReadonlyMap<string, string>,
    now: number,
    tx: StoreSession,
  ): Promise<OwnerTransfer[]> {
    const transfers: OwnerTransfer[] = [];
    for (const receiver of new Set(to.values())) {
      const moved = await transferConversations(
        orgId,
        userId,
        [...to.keys()].filter((id) => to.get(id) === receiver),
        receiver,
        tx,
      );
      if (moved.length === 0) continue;
      await this.workspaces.retireRoots(orgId, moved, receiver, now, tx);
      for (const sessionId of moved)
        transfers.push({ sessionId, to: receiver });
    }
    return transfers;
  }

  /**
   * An org's deletion (CLEANUP-G1): the durable job that erases what the org
   * holds beyond what the request erased itself — its sessions with their
   * journals, its documents, its data keys and its audit chain. An org whose
   * job already exists keeps it (false).
   */
  async requestOrg(orgId: string, byUserId: string): Promise<boolean> {
    const now = await this.jobs.now();
    return this.transaction((tx) =>
      this.jobs.requestOrg(
        {
          orgId,
          by: principalRefFor(byUserId),
          requestedAt: now,
          auditRetentionDays: 0,
        },
        tx,
      ),
    );
  }
}

const HAND_OVER_CHUNK = 1_000;

/** Before any of them moves: a project that was the person's `alone` goes to someone else, and with it would every chat still open to it. */
const closeChats = async (
  orgId: string,
  userId: string,
  alone: readonly string[],
  tx?: StoreSession,
): Promise<void> => {
  if (alone.length > 0)
    await getConversationRepository().closeToProjects(orgId, userId, alone, tx);
};

/** Whether the account is removed at `since`, held until `tx` ends; not asked when `since` is undefined. */
const stillRemoved = async (
  orgId: string,
  userId: string,
  since: Date | null | undefined,
  tx?: StoreSession,
): Promise<boolean> =>
  since === undefined ||
  (await getUserRepository().holdRemoved(orgId, userId, since, tx)) !== null;

/**
 * Hands over what a removed person still owns and others can open, by the rule of the removal, which hands nothing over
 * where a delete doesn't erase; returns the ones left as they are. Again after a stop it finds the rest.
 * One shared with its heir alone looks after the move like one that was the person's alone; the heir's role in it, kept
 * with the removal, tells them apart, also at the purge.
 * `removedSince`: as in `PrincipalDeletionService.passOn`, for a caller the account may be restored under.
 */
export async function passOnConversations(
  orgId: string,
  userId: string,
  deletion: () => Pick<PrincipalDeletionService, 'passOn'> = () =>
    new PrincipalDeletionService(),
  removedSince?: Date | null,
): Promise<string[]> {
  const stored = await getUserRepository().getAny(orgId, userId);
  const roles = stored?.purge?.heirProjectRoles ?? [];
  const wasShared = new Set(roles.map((role) => role.projectId));
  const { to, left, alone } = await receiversOf(orgId, userId, {
    later: true,
    wasShared,
  });
  if (to.size === 0) return [...left];
  if (transactionsAvailable()) {
    await deletion().passOn(orgId, userId, to, removedSince, alone);
    return [...left];
  }
  if (!(await stillRemoved(orgId, userId, removedSince))) return [...left];
  await closeChats(orgId, userId, alone);
  // A store without transactions runs no harness, so no conversation there has a workspace to retire.
  for (const receiver of new Set(to.values())) {
    const ids = [...to.keys()].filter((id) => to.get(id) === receiver);
    for (let at = 0; at < ids.length; at += HAND_OVER_CHUNK)
      await getConversationRepository().transferOwners(
        orgId,
        ids.slice(at, at + HAND_OVER_CHUNK),
        userId,
        receiver,
      );
  }
  return [...left];
}

export { earliestActiveAdmin };

/**
 * The conversations a removal left because their project was still to move (`receiversOf`): once the projects have, to
 * whoever got each. Nothing where a delete doesn't erase (`deletion` null), nor once the account is restored.
 */
export async function passOnWithProjects(
  { orgId, _id: userId, deletedAt }: UserDto,
  deletion: PrincipalDeletionService | null,
): Promise<void> {
  if (!deletion || !(await erasureOnDelete(orgId))) return;
  await passOnConversations(
    orgId,
    userId,
    () => deletion,
    removedAt(deletedAt),
  );
}
