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
import { getConversationRepository } from '../../../libs/repositories/conversation';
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

/** `owner`: null while it is in the name of the removed person or of a removed account. `ownerOnly`: nobody else can open it. */
interface ProjectOfOthers {
  owner: string | null;
  ownerOnly: boolean;
}

/**
 * Whether others than `userId` can open the project (null: nobody can), and whose it is: a deactivated owner's too, as
 * the account may come back.
 */
async function projectOfOthers(
  orgId: string,
  userId: string,
  projectId: string,
): Promise<ProjectOfOthers | null> {
  const project = await getProjectRepository().getLive(projectId);
  if (!project || project.orgId !== orgId) return null;
  const ownerOnly = !isSharedProject(project);
  if (project.userId === userId)
    return ownerOnly ? null : { owner: null, ownerOnly };
  const owner = await getUserRepository().getAny(orgId, project.userId);
  return {
    owner: owner && !owner.isDeleted ? project.userId : null,
    ownerOnly,
  };
}

/** `userId`'s own conversations, each with the project others can open it through, if any. */
async function withProjects(
  orgId: string,
  userId: string,
): Promise<Array<OwnedForHandover & { project: ProjectOfOthers | null }>> {
  const owned = await ownedConversations(orgId, userId);
  const projects = new Map<string, ProjectOfOthers | null>();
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
 * Who takes over each of the user's own conversations. One open to a project goes to the project's owner, who can open
 * it already; while the project has none it is `left` as it is, for no admin to get into a project they were not in.
 * One shared only with named people goes to the org's earliest active admin. The rest nobody else can open.
 * `later`: long after the removal. A project only its owner can open may have been the person's alone, handed over before
 * `transferProjects` made its chats private, so its chats are left too.
 */
async function receiversOf(
  orgId: string,
  userId: string,
  { later = false } = {},
): Promise<{
  owned: OwnedForHandover[];
  to: Map<string, string>;
  left: Set<string>;
}> {
  const owned = await withProjects(orgId, userId);
  const toAdmin = owned.filter((s) => s.project === null && s.shared);
  const admin =
    toAdmin.length > 0 ? await earliestActiveAdmin(orgId, userId) : null;
  if (toAdmin.length > 0 && admin === null) throw new NoAdminForHandoverError();
  const to = new Map<string, string>();
  const left = new Set<string>();
  for (const { sessionId, shared, project } of owned) {
    const holder = later && project?.ownerOnly ? null : project?.owner;
    const receiver = project ? holder : shared ? admin : null;
    if (receiver) to.set(sessionId, receiver);
    else if (project) left.add(sessionId);
  }
  return { owned, to, left };
}

const HAND_OVER_CHUNK = 1_000;

/**
 * Hands over what a removed person still owns and others can open, by the rule of the removal, which hands nothing over
 * where a delete doesn't erase; returns the ones left as they are. It needs no transaction: a repeat finds the rest.
 */
export async function passOnConversations(
  orgId: string,
  userId: string,
): Promise<string[]> {
  const { to, left } = await receiversOf(orgId, userId, { later: true });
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
    await receiversOf(orgId, userId);
  }

  /**
   * A user's own conversations when the user is deleted (CLEANUP-G2), once
   * their projects are handed over: the ones others can open pass on
   * or stay (`receiversOf`), so nobody loses them; the others are marked deleted and
   * their erasure enqueued. The job journals each move and erases the uploads
   * the user never sent.
   */
  async handOverUser(
    orgId: string,
    userId: string,
    byUserId: string,
  ): Promise<{ erased: number; transferred: number }> {
    const { owned, to, left } = await receiversOf(orgId, userId);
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
