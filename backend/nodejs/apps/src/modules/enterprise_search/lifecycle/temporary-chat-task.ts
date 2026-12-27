import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type {
  ConversationRepository,
  ExpiredTemporaryCursor,
} from '../../../libs/repositories/conversation';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  deleteTemporaryChatAttachments,
  newCleanupProgress,
} from '../utils/temporary-chat-cleanup';
import { eraseStoredOutputs } from './janitor-tasks';
import type { ConversationPurgeSteps } from './janitor-tasks';

export const TEMPORARY_CHAT_SWEEP_BATCH = 200;
// The runner drops the cursor of a batch that outlives its tick (5 minutes), so slow failures end a batch early.
const BATCH_BUDGET_MS = 60_000;

const asCursor = (raw: unknown): ExpiredTemporaryCursor | null => {
  if (raw === null || typeof raw !== 'object') return null;
  const { expiresAt, id } = raw as Record<string, unknown>;
  return typeof expiresAt === 'number' && typeof id === 'string'
    ? { expiresAt, id }
    : null;
};

/**
 * Removes temporary chats past `expiresAt`: their attachments, artifacts and storage folders first, then the chat
 * itself, so a failed file cleanup leaves the row for a retry. A TTL index cannot do this on MongoDB, which would drop
 * the row and strand the files. Everything goes with the org's service tokens, so a chat whose owner was removed or
 * locked out ends too. Each pass goes on after the last chat it handled, so chats that keep failing never hold back
 * the later ones; the pass that reaches the end starts over, and there a failed chat is tried again.
 */
export function createTemporaryChatSweepTask(
  appConfig: AppConfig,
  steps: Pick<ConversationPurgeSteps, 'artifacts' | 'purgeFolders'>,
  repo: () => Pick<
    ConversationRepository,
    'isConnected' | 'listExpiredTemporary' | 'hardDeleteTemporary'
  > = getConversationRepository,
): JanitorTask {
  const name = 'temporaryChatSweep';
  // The chat a batch was last on, and its uploads that are done with. A batch the runner gives up starts at the same chat
  // again, and its messages still name every upload: without this, a chat with many would never end, nor any after it.
  let current = { id: '', done: newCleanupProgress() };
  return {
    name,
    intervalMs: 60_000,
    leased: true,
    defaultEnabled: true,
    // Removing a chat at its expiry is the feature itself, not a clean-up that needs a trial run first.
    defaultDryRun: false,
    settingKeys: [],
    available: () => true,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      const store = repo();
      if (!store.isConnected()) return result;
      const expired = await store.listExpiredTemporary(
        ctx.now,
        asCursor(ctx.cursor.after),
        TEMPORARY_CHAT_SWEEP_BATCH,
      );
      const stopAt = Date.now() + BATCH_BUDGET_MS;
      // A chat with many files ends at the budget too, between two pages. It then comes first in the next batch, where the
      // budget doesn't cut it: another replica, which may run that one, asks for its files from the start again.
      const budget = AbortSignal.timeout(BATCH_BUDGET_MS);
      let last: ExpiredTemporaryCursor | null = null;
      for (const row of expired) {
        if (last !== null && Date.now() >= stopAt) break;
        // The runner gave this batch up: another pass may already have the rest.
        ctx.signal?.throwIfAborted();
        const before = last;
        const signal =
          before === null
            ? ctx.signal
            : AbortSignal.any([budget, ...(ctx.signal ? [ctx.signal] : [])]);
        last = { expiresAt: row.expiresAt, id: row.id };
        result.processed += 1;
        if (!row.userId) {
          result.skipped += 1;
          continue;
        }
        if (ctx.task.dryRun) {
          result.deleted += 1;
          continue;
        }
        if (current.id !== row.id)
          current = { id: row.id, done: newCleanupProgress() };
        const { done } = current;
        try {
          const removed = await forEnumeratedOrg(
            row.orgId,
            `janitor.${name}`,
            async () => {
              await deleteTemporaryChatAttachments(
                appConfig,
                row.id,
                row,
                signal,
                done,
              );
              const outputsGone = await eraseStoredOutputs(
                steps,
                { orgId: row.orgId, ownerId: row.userId, id: row.id },
                signal,
              );
              if (!outputsGone) throw new Error('artifacts left to erase');
              ctx.signal?.throwIfAborted();
              return store.hardDeleteTemporary(row.id, {
                orgId: row.orgId,
                userId: row.userId,
              });
            },
          );
          if (removed) result.deleted += 1;
        } catch {
          if (before !== null && budget.aborted) {
            last = before;
            result.processed -= 1;
            break;
          }
          result.failed += 1;
          ctx.logger.warn(
            'Temporary chat file cleanup failed; leaving row for retry',
            { task: name, conversationId: row.id },
          );
        }
      }
      result.more =
        result.processed < expired.length ||
        expired.length === TEMPORARY_CHAT_SWEEP_BATCH;
      result.cursor = { after: result.more ? last : null };
      return result;
    },
  };
}
