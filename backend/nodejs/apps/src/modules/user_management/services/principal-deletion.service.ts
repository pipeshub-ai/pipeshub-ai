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
} from '../../../libs/repositories/agent-harness/org-deletion';
import { createPrincipalErasureJobs } from '../../../libs/repositories/agent-harness/principal-erasure';
import { createErasureJobStore } from '../../../libs/repositories/agent-harness/session-erasure';
import {
  getUserRepository,
  type UserDto,
  type UserRepository,
} from '../../../libs/repositories/user';
import { createWorkspaceRepository } from '../../../libs/repositories/agent-harness/workspace';
import { OwnerTransfer } from '../../agent-harness/domain/principal-erasure';
import { principalRefFor } from '../../agent-harness/domain/run-spec';
import { PrincipalErasureJobStore } from '../../agent-harness/ports/principal-erasure';
import { SessionErasureQueue } from '../../agent-harness/ports/session-erasure';
import { WorkspaceRepository } from '../../agent-harness/ports/workspace-store';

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
  tx: StoreSession,
): Promise<string | null> {
  for (let attempt = 0; attempt < ADMIN_TRIES; attempt += 1) {
    const admin = await earliestActiveAdmin(orgId, except, tx);
    if (admin === null) return null;
    if (await getUserRepository().holdLiveAdmin(orgId, admin, tx)) return admin;
  }
  throw new Error('The admin who takes the shared chats over kept changing');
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

  /** Throws as ``handOverUser`` would for want of an admin, writing nothing: a delete checks this first, and hands over only
   * with the removal, so a delete that stops on the way leaves the person's conversations as they were. */
  async assertHandOverPossible(orgId: string, userId: string): Promise<void> {
    const owned = await ownedConversations(orgId, userId);
    if (
      owned.some((session) => session.shared) &&
      (await earliestActiveAdmin(orgId, userId)) === null
    )
      throw new NoAdminForHandoverError();
  }

  /**
   * Removes the account as `markDeleted` does with `removal`, and in the same
   * transaction hands over its conversations (CLEANUP-G2): the
   * private ones are marked deleted and their erasure enqueued; the ones
   * shared with others move to the org's earliest active admin, so nobody
   * they were shared with loses them. Each moved conversation's workspace is
   * retired with it, so the admin never reaches what the user's runs wrote
   * there; the job deletes its manifests, heads and write leases (not the
   * sealed file objects or the session's key), then opens it to the admin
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
      const owned = await ownedConversations(orgId, userId, tx);
      const sharedIds = owned
        .filter((session) => session.shared)
        .map((session) => session.sessionId);
      const admin =
        sharedIds.length > 0 ? await heldAdmin(orgId, userId, tx) : null;
      if (sharedIds.length > 0 && admin === null)
        throw new NoAdminForHandoverError();
      const erased = owned
        .filter((session) => !session.shared)
        .map((session) => session.sessionId);
      // Only what this transaction moved is retired and journaled: a conversation another deletion of the person
      // moved first is already the admin's, and its workspace may hold what the admin wrote since.
      const moved =
        admin !== null && sharedIds.length > 0
          ? await transferConversations(orgId, userId, sharedIds, admin, tx)
          : [];
      if (admin !== null && moved.length > 0) {
        await this.workspaces.retireRoots(orgId, moved, admin, now, tx);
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
      const moves: OwnerTransfer[] =
        admin === null
          ? []
          : moved.map((sessionId) => ({ sessionId, to: admin }));
      await this.jobs.requestUser(
        { orgId, userId, by, requestedAt: now, transfers: moves },
        tx,
      );
      return removed;
    });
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
