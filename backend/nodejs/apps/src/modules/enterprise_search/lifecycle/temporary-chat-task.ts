import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { ConversationRepository } from '../../../libs/repositories/conversation';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  mintTemporaryChatCleanupAuthorization,
  purgeTemporaryChatSideEffects,
} from '../utils/temporary-chat-cleanup';

export const TEMPORARY_CHAT_SWEEP_BATCH = 200;

/**
 * Removes temporary chats past `expiresAt`: their artifacts and attachments first, then the chat itself, so a failed
 * file cleanup leaves the row for the next tick. A TTL index cannot do this on MongoDB, which would drop the row and
 * strand the files. A row that keeps failing is retried every tick, as before the janitor ran it.
 */
export function createTemporaryChatSweepTask(
  appConfig: AppConfig,
  repo: () => Pick<
    ConversationRepository,
    'isConnected' | 'listExpiredTemporary' | 'hardDeleteTemporary'
  > = getConversationRepository,
): JanitorTask {
  const name = 'temporaryChatSweep';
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
        TEMPORARY_CHAT_SWEEP_BATCH,
      );
      for (const row of expired) {
        result.processed += 1;
        if (!row.userId) {
          result.skipped += 1;
          continue;
        }
        if (ctx.task.dryRun) {
          result.deleted += 1;
          continue;
        }
        try {
          const removed = await forEnumeratedOrg(
            row.orgId,
            `janitor.${name}`,
            async () => {
              await purgeTemporaryChatSideEffects(appConfig, row.id, {
                authorization: mintTemporaryChatCleanupAuthorization(
                  appConfig,
                  { orgId: row.orgId, userId: row.userId },
                ),
                orgId: row.orgId,
                userId: row.userId,
              });
              return store.hardDeleteTemporary(row.id, {
                orgId: row.orgId,
                userId: row.userId,
              });
            },
          );
          if (removed) result.deleted += 1;
        } catch {
          result.failed += 1;
          ctx.logger.warn(
            'Temporary chat file cleanup failed; leaving row for retry',
            { task: name, conversationId: row.id },
          );
        }
      }
      result.more =
        !ctx.task.dryRun && expired.length === TEMPORARY_CHAT_SWEEP_BATCH;
      return result;
    },
  };
}
