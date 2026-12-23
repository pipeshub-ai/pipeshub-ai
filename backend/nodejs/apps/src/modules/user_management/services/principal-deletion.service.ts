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
import { getProjectRepository } from '../../../libs/repositories/project';
import { getUserRepository } from '../../../libs/repositories/user';
import { Logger } from '../../../libs/services/logger.service';
import { OwnerTransfer } from '../../agent-harness/domain/principal-erasure';
import { principalRefFor } from '../../agent-harness/domain/run-spec';
import { PrincipalErasureJobStore } from '../../agent-harness/ports/principal-erasure';
import { SessionErasureQueue } from '../../agent-harness/ports/session-erasure';
import { isSharedProject } from './user-lifecycle.service';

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

/**
 * Whether others than `userId` can open the project (null: nobody can), and whose it is: a deactivated owner's too, as
 * the account may come back. `owner` is null while it is in the name of `userId` or of a removed account.
 */
async function projectOfOthers(
  orgId: string,
  userId: string,
  projectId: string,
): Promise<{ owner: string | null } | null> {
  const project = await getProjectRepository().getLive(projectId);
  if (!project || project.orgId !== orgId) return null;
  if (project.userId === userId)
    return isSharedProject(project) ? { owner: null } : null;
  const owner = await getUserRepository().getAny(orgId, project.userId);
  return { owner: owner && !owner.isDeleted ? project.userId : null };
}

/** `userId`'s own conversations, each with the project others can open it through, if any. */
async function withProjects(
  orgId: string,
  userId: string,
): Promise<
  Array<OwnedForHandover & { project: { owner: string | null } | null }>
> {
  const owned = await ownedConversations(orgId, userId);
  const projects = new Map<string, { owner: string | null } | null>();
  for (const { projectId } of owned) {
    if (projectId && !projects.has(projectId))
      projects.set(projectId, await projectOfOthers(orgId, userId, projectId));
  }
  return owned.map((session) => ({
    ...session,
    project: (session.projectId && projects.get(session.projectId)) || null,
  }));
}

/**
 * The conversations of a removed person that are still theirs and open to others through a project, which had no owner
 * to take them: the erasure of the account leaves them and their files.
 */
export async function conversationsLeftBehind(
  orgId: string,
  userId: string,
): Promise<string[]> {
  return (await withProjects(orgId, userId))
    .filter((session) => session.project !== null)
    .map((session) => session.sessionId);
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
  ) {}

  /** Throws as ``handOverUser`` would when nobody can take a conversation over, writing nothing: a delete checks this before
   * the steps that can hang, and hands over only after them, so a hung step leaves the person's conversations as they were. */
  async assertHandOverPossible(orgId: string, userId: string): Promise<void> {
    await this.receivers(orgId, userId);
  }

  /**
   * Who takes over each of the user's own conversations. One open to a project goes to the project's owner, who can open
   * it already; while the project has none it is `left` as it is, for no admin to get into a project they were not in.
   * One shared only with named people goes to the org's earliest active admin. The rest nobody else can open.
   */
  private async receivers(
    orgId: string,
    userId: string,
  ): Promise<{
    owned: OwnedForHandover[];
    to: Map<string, string>;
    left: Set<string>;
  }> {
    const owned = await withProjects(orgId, userId);
    const toAdmin = owned.filter((s) => s.project === null && s.shared);
    const admin =
      toAdmin.length > 0 ? await earliestActiveAdmin(orgId, userId) : null;
    if (toAdmin.length > 0 && admin === null)
      throw new NoAdminForHandoverError();
    const to = new Map<string, string>();
    const left = new Set<string>();
    for (const { sessionId, shared, project } of owned) {
      const receiver = project ? project.owner : shared ? admin : null;
      if (receiver) to.set(sessionId, receiver);
      else if (project) left.add(sessionId);
    }
    return { owned, to, left };
  }

  /**
   * A user's own conversations when the user is deleted (CLEANUP-G2), once
   * their projects are handed over: the ones others can open pass on
   * or stay (`receivers`), so nobody loses them; the others are marked deleted and
   * their erasure enqueued. The job journals each move and erases the uploads
   * the user never sent.
   */
  async handOverUser(
    orgId: string,
    userId: string,
    byUserId: string,
  ): Promise<{ erased: number; transferred: number }> {
    const { owned, to, left } = await this.receivers(orgId, userId);
    const now = await this.jobs.now();
    const by = principalRefFor(byUserId);
    const erased = owned
      .filter(({ sessionId }) => !to.has(sessionId) && !left.has(sessionId))
      .map((session) => session.sessionId);
    const transfers: OwnerTransfer[] = [...to].map(([sessionId, receiver]) => ({
      sessionId,
      to: receiver,
    }));
    // One write per kind and receiver, not per conversation: a person may own thousands, all in this one transaction.
    await this.transaction(async (tx) => {
      for (const receiver of new Set(to.values())) {
        const moved = transfers.filter((t) => t.to === receiver);
        await transferConversations(
          orgId,
          userId,
          moved.map((t) => t.sessionId),
          receiver,
          tx,
        );
      }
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
        { orgId, userId, by, requestedAt: now, transfers },
        tx,
      );
    });
    if (left.size > 0)
      Logger.getInstance().info(
        'Conversations left with their removed owner: their project has no owner',
        { orgId, count: left.size },
      );
    return {
      erased: erased.length,
      transferred: transfers.length,
    };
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

export { earliestActiveAdmin };
