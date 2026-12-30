import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { retentionMs } from '../../../libs/janitor/data-retention';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type {
  ConversationRepository,
  DeletedSessionCursor,
  DeletedSessionDto,
  UndatedDeletedSession,
} from '../../../libs/repositories/conversation';
import { getSlackThreadRepository } from '../../../libs/repositories/slack-thread';
import type { SlackThreadRepository } from '../../../libs/repositories/slack-thread';
import { docStore } from '../../../libs/repositories/store-select';
import type {
  JanitorBatchResult,
  JanitorContext,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { scopedStorageServiceJwtGenerator } from '../../../libs/utils/createJwt';
import { executeConnectorCommand } from '../../tokens_manager/utils/connector.utils';
import { createConversationEraser } from '../../../libs/repositories/agent-harness/conversation-eraser';
import { inDurableTransaction } from '../../../libs/repositories/agent-harness/durable-transaction';
import { markConversationsErased } from '../../../libs/repositories/agent-harness/org-deletion';
import { createErasureJobStore } from '../../../libs/repositories/agent-harness/session-erasure';
import { erasureOnDelete } from '../../agent-harness/config';
import type {
  ArtifactEraser,
  ConversationEraser,
  ConversationStateLookup,
} from '../../agent-harness/ports/session-erasure';
import { HarnessArtifactEraser } from '../adapters/harness-artifact-eraser';
import {
  ConversationAccessRevoker,
  QueryServiceConfig,
  RevocationTarget,
} from './access-revocation';

const MINUTE_MS = 60_000;
const REVOKE_BATCH = 25;
const PURGE_BATCH = 5;
// Pages of artifacts one session's purge erases before it waits for the next batch.
const ARTIFACT_PAGES_PER_SESSION = 20;
const FOLDER_PURGE_TIMEOUT_MS = 120_000;
const BACKFILL_BATCH = 500;
/**
 * A chat handed to the agent harness's erasure that is still here this long after is taken back by the purge: a job
 * erases a session in minutes, so one this old is stuck, or the harness was turned off before it ran.
 */
export const HARNESS_ERASURE_STALL_MS = 24 * 60 * MINUTE_MS;
const LEGACY_BATCH = 500;

export interface ChatLifecycleConfig extends QueryServiceConfig {
  storageEndpoint: string;
}

/** What the purge removes besides the conversation's own rows; each step can run again. */
export interface ConversationPurgeSteps {
  revoke(target: RevocationTarget): Promise<boolean>;
  artifacts: Pick<ArtifactEraser, 'eraseConversation'>;
  /** The files stored under the conversation's storage folders that no record names any more. */
  purgeFolders(
    orgId: string,
    ownerId: string | undefined,
    conversationId: string,
  ): Promise<void>;
  slackThreads: Pick<SlackThreadRepository, 'deleteByConversationIds'>;
  /** Its chat attachments, citations, messages, legacy copy and inbox notices, and the session last. */
  conversations: ConversationEraser & ConversationStateLookup;
  /**
   * Where a delete in the session's org erases through the agent harness, hands the session to that erasure, as a
   * single chat delete does, so the runs, journal, payloads and workspaces go too; true when it did.
   */
  handToHarness(session: DeletedSessionDto): Promise<boolean>;
}

const empty = (): JanitorBatchResult => ({
  processed: 0,
  deleted: 0,
  skipped: 0,
  failed: 0,
  more: false,
});

/** The cross-org reads need the jobs role on PostgreSQL. */
const crossOrgReadable = (): boolean =>
  docStore() !== 'postgres' || !!process.env.PG_JOBS_URL;

const asCursor = (raw: unknown): DeletedSessionCursor | null => {
  if (raw === null || typeof raw !== 'object') return null;
  const { deletedAt, id } = raw as Record<string, unknown>;
  return typeof deletedAt === 'number' && typeof id === 'string'
    ? { deletedAt, id }
    : null;
};

const cursorOf = (row: DeletedSessionDto): DeletedSessionCursor => ({
  deletedAt: row.deletedAt,
  id: row.id,
});

export function defaultPurgeSteps(
  config: () => ChatLifecycleConfig,
): ConversationPurgeSteps {
  const queryService = new HarnessArtifactEraser(() => {
    const { aiBackend, jwtSecret, scopedJwtSecret } = config();
    return { aiBackend, jwtSecret, scopedJwtSecret };
  });
  const revoker = new ConversationAccessRevoker(config);
  return {
    revoke: (target) => revoker.revoke(target),
    artifacts: queryService,
    async purgeFolders(orgId, ownerId, conversationId) {
      const { storageEndpoint, scopedJwtSecret } = config();
      const token = scopedStorageServiceJwtGenerator(
        orgId,
        scopedJwtSecret,
        ownerId,
      );
      const response = await executeConnectorCommand(
        `${storageEndpoint}/api/v1/document/internal/conversations/${encodeURIComponent(conversationId)}/purge`,
        HttpMethod.DELETE,
        { authorization: `Bearer ${token}` },
        undefined,
        { timeoutMs: FOLDER_PURGE_TIMEOUT_MS },
      );
      if (response.statusCode < 200 || response.statusCode >= 300)
        throw new Error(
          `conversation folder purge answered ${String(response.statusCode)}`,
        );
    },
    slackThreads: {
      deleteByConversationIds: (orgId, ids) =>
        getSlackThreadRepository().deleteByConversationIds(orgId, ids),
    },
    conversations: createConversationEraser(queryService),
    async handToHarness(session) {
      if (!(await erasureOnDelete(session.orgId))) return false;
      const jobs = createErasureJobStore();
      await inDurableTransaction(async (tx) => {
        await markConversationsErased(
          session.orgId,
          [session.id],
          Date.now(),
          tx,
        );
        await jobs.enqueue(
          {
            orgId: session.orgId,
            sessionId: session.id,
            reason: 'retention',
            by: null,
          },
          tx,
        );
      });
      return true;
    },
  };
}

/**
 * A conversation's artifacts whoever made them, then its storage folders, with the org's service tokens. False when
 * artifacts are left after `ARTIFACT_PAGES_PER_SESSION` pages: the caller keeps the chat and calls again later.
 */
export async function eraseStoredOutputs(
  steps: Pick<ConversationPurgeSteps, 'artifacts' | 'purgeFolders'>,
  chat: { orgId: string; ownerId?: string; id: string },
  signal?: AbortSignal,
): Promise<boolean> {
  for (let page = 0; ; page += 1) {
    if (page === ARTIFACT_PAGES_PER_SESSION) return false;
    signal?.throwIfAborted();
    const erased = await steps.artifacts.eraseConversation(chat.orgId, chat.id);
    if (!erased.remaining) break;
  }
  signal?.throwIfAborted();
  await steps.purgeFolders(chat.orgId, chat.ownerId, chat.id);
  return true;
}

/**
 * The conversation eraser of the agent harness's session erasure: the chat's storage folders and Slack thread links
 * go first, as in the purge's own path, since no harness step reaches them.
 */
export function withConversationLeftovers(
  eraser: ConversationEraser & ConversationStateLookup,
  steps: Pick<ConversationPurgeSteps, 'purgeFolders' | 'slackThreads'>,
): ConversationEraser & ConversationStateLookup {
  return {
    state: (orgId, sessionId) => eraser.state(orgId, sessionId),
    async erase(orgId, sessionId) {
      await steps.purgeFolders(orgId, undefined, sessionId);
      await steps.slackThreads.deleteByConversationIds(orgId, [sessionId]);
      return eraser.erase(orgId, sessionId);
    },
  };
}

/**
 * `conversationPurge`: first revokes what anyone but the owner can still read of deleted chats (always live, it only
 * takes access away from chats nobody can open any more), then removes each deleted chat whose grace window
 * (`softDeleteGraceDays`) has passed, a `store: false` one at once. Where the org's deletes erase through the agent
 * harness, the chat is handed to that erasure; otherwise the purge removes its artifacts whoever made them, its storage
 * folders, its Slack thread links, then its attachments, citations, messages and the session itself, which goes last
 * because it is how a retry finds the rest. A chat whose access is still owed waits for that first, a chat that is no
 * longer deleted is left alone, and chats an erasure job owns are left to it until `HARNESS_ERASURE_STALL_MS` after the
 * handover, then purged here. Dry-run by default.
 */
export function createConversationPurgeTask(
  steps: ConversationPurgeSteps,
  repo: () => Pick<
    ConversationRepository,
    'listRevocationOwed' | 'listPurgeable' | 'markAccessRevoked'
  > = getConversationRepository,
): JanitorTask {
  const name = 'conversationPurge';

  const stalledBefore = (ctx: JanitorContext): number =>
    ctx.now.getTime() - HARNESS_ERASURE_STALL_MS;

  const revokeBatch = async (
    ctx: JanitorContext,
    after: DeletedSessionCursor | null,
  ): Promise<JanitorBatchResult> => {
    const owed = await repo().listRevocationOwed(
      after,
      REVOKE_BATCH,
      stalledBefore(ctx),
    );
    const result = empty();
    for (const session of owed) {
      result.processed += 1;
      const item = `revoke:${session.id}`;
      if (ctx.attempts.blocked(item)) {
        result.skipped += 1;
        continue;
      }
      try {
        await forEnumeratedOrg(session.orgId, `janitor.${name}`, async () => {
          if (!(await steps.revoke(session)))
            throw new Error('access not revoked');
          await repo().markAccessRevoked(
            session.orgId,
            session.id,
            ctx.now.getTime(),
          );
        });
        ctx.attempts.ok(item);
      } catch {
        ctx.attempts.fail(item);
        result.failed += 1;
        if (ctx.attempts.blocked(item))
          ctx.logger.error(
            'Deleted conversation access not revoked; given up',
            {
              task: name,
              conversationId: session.id,
            },
          );
      }
    }
    const last = owed[owed.length - 1];
    result.more = true;
    result.cursor =
      owed.length === REVOKE_BATCH && last
        ? { phase: 'revoke', after: cursorOf(last) }
        : { phase: 'purge', after: null };
    return result;
  };

  const purgeOne = (session: DeletedSessionDto): Promise<boolean> =>
    forEnumeratedOrg(session.orgId, `janitor.${name}`, async () => {
      // Read again before anything is erased: the listing may be stale by now.
      const stillDeleted = async (): Promise<boolean> =>
        (await steps.conversations.state(session.orgId, session.id)) ===
        'deleted';
      if (!(await stillDeleted())) return false;
      // A stalled handover is not handed over again: that would leave it with the same stuck job.
      if (
        session.erasureRequestedAt === undefined &&
        (await steps.handToHarness(session))
      )
        return true;
      if (!(await eraseStoredOutputs(steps, session))) return false;
      await steps.slackThreads.deleteByConversationIds(session.orgId, [
        session.id,
      ]);
      if (!(await stillDeleted())) return false;
      await steps.conversations.erase(session.orgId, session.id);
      return true;
    });

  const purgeBatch = async (
    ctx: JanitorContext,
    after: DeletedSessionCursor | null,
  ): Promise<JanitorBatchResult> => {
    const cutoff =
      ctx.now.getTime() - retentionMs(ctx.settings, 'softDeleteGraceDays');
    const due = await repo().listPurgeable(
      cutoff,
      after,
      PURGE_BATCH,
      stalledBefore(ctx),
    );
    const result = empty();
    for (const session of due) {
      result.processed += 1;
      const item = `session:${session.id}`;
      if (session.accessRevokedAt === undefined || ctx.attempts.blocked(item)) {
        result.skipped += 1;
        continue;
      }
      if (ctx.task.dryRun) {
        result.deleted += 1;
        continue;
      }
      if (session.erasureRequestedAt !== undefined)
        ctx.logger.warn(
          'Harness erasure of a deleted conversation stalled; purging it here',
          {
            task: name,
            conversationId: session.id,
            handedOverAt: session.erasureRequestedAt,
          },
        );
      try {
        if (await purgeOne(session)) {
          ctx.attempts.ok(item);
          result.deleted += 1;
        } else {
          result.skipped += 1;
        }
      } catch (error: unknown) {
        ctx.attempts.fail(item);
        result.failed += 1;
        ctx.logger.warn('Deleted conversation not purged; retried later', {
          task: name,
          conversationId: session.id,
          errorType: error instanceof Error ? error.name : typeof error,
        });
      }
    }
    const last = due[due.length - 1];
    if (due.length === PURGE_BATCH && last)
      return {
        ...result,
        more: true,
        cursor: { phase: 'purge', after: cursorOf(last) },
      };
    return { ...result, more: false, cursor: { phase: 'revoke', after: null } };
  };

  return {
    name,
    intervalMs: 5 * MINUTE_MS,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: ['softDeleteGraceDays'],
    available: crossOrgReadable,
    runBatch(ctx) {
      const after = asCursor(ctx.cursor.after);
      return ctx.cursor.phase === 'purge'
        ? purgeBatch(ctx, after)
        : revokeBatch(ctx, after);
    },
  };
}

/** A delete set the session's last activity to its own time; without one, its last change dates it, else now. */
export const deletedAtOf = (
  session: UndatedDeletedSession,
  nowMs: number,
): number => session.lastActivityAt ?? session.updatedAt ?? nowMs;

/**
 * `conversationDeletedAtBackfill`: dates the chats deleted before deletes recorded `deletedAt` (`deletedAtOf`), which
 * makes them purgeable once the grace window has passed. Dry-run by default, so old deletions are purged only after an
 * admin turns it on.
 */
export function createDeletedAtBackfillTask(
  repo: () => Pick<
    ConversationRepository,
    'listUndatedDeleted' | 'setDeletedAtIfUndated'
  > = getConversationRepository,
): JanitorTask {
  return {
    name: 'conversationDeletedAtBackfill',
    intervalMs: 60 * MINUTE_MS,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: [],
    available: crossOrgReadable,
    async runBatch(ctx) {
      const after =
        typeof ctx.cursor.after === 'string' ? ctx.cursor.after : null;
      // Paged by id in both modes: a row it cannot date (no organisation) is passed, not read again by every run.
      const page = await repo().listUndatedDeleted(after, BACKFILL_BATCH);
      const updated =
        ctx.task.dryRun || page.length === 0
          ? 0
          : await repo().setDeletedAtIfUndated(
              page.map((s) => ({
                orgId: s.orgId,
                id: s.id,
                deletedAt: deletedAtOf(s, ctx.now.getTime()),
              })),
            );
      const last = page[page.length - 1];
      const next = page.length === BACKFILL_BATCH && last ? last.id : null;
      return {
        processed: page.length,
        deleted: ctx.task.dryRun ? page.length : updated,
        skipped: ctx.task.dryRun ? 0 : page.length - updated,
        failed: 0,
        more: next !== null,
        cursor: { after: next },
      };
    },
  };
}

/**
 * `legacyConversationDrop`: removes MongoDB's pre-migration `conversations` and `agentconversations` copies the
 * chat sessions migration flagged, only where their session exists. Dry-run by default. PostgreSQL never held them.
 */
export function createLegacyConversationDropTask(
  migrated: () => Promise<{ chat: boolean; agent: boolean }>,
  repo: () => Pick<
    ConversationRepository,
    'dropMigratedLegacyCopies'
  > = getConversationRepository,
): JanitorTask {
  return {
    name: 'legacyConversationDrop',
    intervalMs: 24 * 60 * MINUTE_MS,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: [],
    available: () => docStore() !== 'postgres',
    async runBatch(ctx) {
      const flags = await migrated();
      const kind = ctx.cursor.kind === 'agent' ? 'agent' : 'chat';
      const after =
        typeof ctx.cursor.after === 'string' ? ctx.cursor.after : null;
      const next = (
        more: boolean,
        cursor: Record<string, unknown>,
      ): Pick<JanitorBatchResult, 'more' | 'cursor'> => ({
        more,
        cursor,
      });
      if (!flags[kind]) {
        return {
          ...empty(),
          ...(kind === 'chat'
            ? next(true, { kind: 'agent', after: null })
            : next(false, { kind: 'chat', after: null })),
        };
      }
      const page = await repo().dropMigratedLegacyCopies(
        kind,
        after,
        LEGACY_BATCH,
        ctx.task.dryRun,
      );
      const counts = {
        processed: page.scanned,
        deleted: ctx.task.dryRun ? page.matched : page.deleted,
        skipped: page.scanned - page.matched,
        failed: 0,
      };
      if (page.next !== null)
        return { ...counts, ...next(true, { kind, after: page.next }) };
      return {
        ...counts,
        ...(kind === 'chat'
          ? next(true, { kind: 'agent', after: null })
          : next(false, { kind: 'chat', after: null })),
      };
    },
  };
}
