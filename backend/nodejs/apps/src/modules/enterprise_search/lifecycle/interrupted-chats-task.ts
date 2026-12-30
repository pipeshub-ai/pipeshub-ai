import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { ConversationRepository } from '../../../libs/repositories/conversation';
import { docStore } from '../../../libs/repositories/store-select';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { failInterruptedRun } from '../utils/utils';

const BATCH = 200;
/** Fits runs that beat once a minute, as those of the release before the 15 s heartbeat do: they run beside this one during an update. */
const LOOK_MS = 60 * 1000;
/** Sightings without a sign of life in between, `LOOK_MS` apart, after which a run counts as dead. */
const SIGHTINGS = 3;
// Also keeps the read to the recent part of the activity index.
const LOOK_BACK_MS = 30 * 24 * 60 * 60 * 1000;

/** What the last ticks saw of one silent chat; kept in the task's cursor. */
interface Sighting {
  activity: number;
  times: number;
  at: number;
}

/**
 * Marks as failed the chats that still say "in progress" though their run is gone: its process was killed, or the
 * database was away when the run's end was to be saved. Every live run, in any process and with or without a browser,
 * moves the chat's `lastActivityAt` every 15 s (`keepRunAlive`), so a chat is taken only after it stayed silent over
 * several ticks. One look is not enough: right after a database outage the live runs look silent too, until they beat.
 */
export function createInterruptedChatsTask(
  repo: () => Pick<
    ConversationRepository,
    'isConnected' | 'listIdleRuns'
  > = getConversationRepository,
  fail: typeof failInterruptedRun = failInterruptedRun,
): JanitorTask {
  const name = 'interruptedChats';
  return {
    name,
    intervalMs: LOOK_MS,
    leased: true,
    defaultEnabled: true,
    // Telling the user their answer was cut off removes nothing, so it needs no trial run.
    defaultDryRun: false,
    settingKeys: [],
    // The read across organisations needs the jobs role on PostgreSQL.
    available: () => docStore() !== 'postgres' || !!process.env.PG_JOBS_URL,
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
      const now = ctx.now.getTime();
      const before = (ctx.cursor.seen ?? {}) as Record<string, Sighting>;
      const seen: Record<string, Sighting> = {};
      const silent = await store.listIdleRuns(
        now - LOOK_BACK_MS,
        now - 2 * LOOK_MS,
        BATCH,
      );
      for (const chat of silent) {
        const last = before[chat.id];
        const same = last?.activity === chat.lastActivityAt ? last : undefined;
        // Ticks closer together than that say nothing new; the tenth is for a timer that fires a little early.
        const counts = !same || now - same.at >= 0.9 * LOOK_MS;
        const sighting: Sighting = counts
          ? {
              activity: chat.lastActivityAt,
              times: (same?.times ?? 0) + 1,
              at: now,
            }
          : same;
        if (sighting.times < SIGHTINGS) {
          seen[chat.id] = sighting;
          continue;
        }
        result.processed += 1;
        if (ctx.task.dryRun) {
          result.deleted += 1;
          continue;
        }
        try {
          const marked = await forEnumeratedOrg(
            chat.orgId,
            `janitor.${name}`,
            () => fail(chat),
          );
          if (marked) result.deleted += 1;
          else result.skipped += 1;
        } catch (error: unknown) {
          result.failed += 1;
          seen[chat.id] = sighting;
          ctx.logger.warn('Interrupted chat not marked as failed; retried', {
            task: name,
            conversationId: chat.id,
            errorType: error instanceof Error ? error.name : typeof error,
          });
        }
      }
      return { ...result, cursor: { seen } };
    },
  };
}
