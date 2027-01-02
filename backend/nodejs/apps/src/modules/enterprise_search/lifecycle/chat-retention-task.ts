import { retentionMs } from '../../../libs/janitor/data-retention';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { forEachOrg } from '../../../libs/services/janitor/orgs';
import type { JanitorTask } from '../../../libs/services/janitor/types';

const BATCH = 500;

/**
 * Chat retention: chats nobody has used for `chatRetentionDays` are deleted, organisation by organisation, as if their
 * owner had deleted them; the conversation purge erases them (files, artifacts, shares) after `softDeleteGraceDays`.
 * Pinned and temporary chats stay. Off until an admin turns it on (`dataRetention.tasks.chatRetention`), because it
 * removes live chats.
 */
export function createChatRetentionTask(): JanitorTask {
  return {
    name: 'chatRetention',
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: false,
    defaultDryRun: false,
    settingKeys: ['chatRetentionDays'],
    available: () => true,
    runBatch(ctx) {
      const cutoff =
        ctx.now.getTime() - retentionMs(ctx.settings, 'chatRetentionDays');
      const dryRun = ctx.task.dryRun;
      return forEachOrg(ctx, { includeDeleted: false }, async (orgId) => {
        // only `unowned` rows come without an org, and this task asks for none
        if (orgId === null) {
          return {
            processed: 0,
            deleted: 0,
            skipped: 0,
            failed: 0,
            next: null,
          };
        }
        // the task contract: no destructive write once the runner has given up on this batch
        ctx.signal?.throwIfAborted();
        const n = await getConversationRepository().softDeleteInactiveBefore(
          orgId,
          cutoff,
          BATCH,
          dryRun,
        );
        // a dry-run count does not shrink, so it moves on to the next organisation
        return {
          processed: n,
          // in a dry run, the chats that would go
          deleted: n,
          skipped: 0,
          failed: 0,
          next: !dryRun && n === BATCH ? 'more' : null,
        };
      });
    },
  };
}
