import type { OutboxRepository } from '../../../../libs/repositories/outbox/types';
import { changedContents, memoryIndexWakeUp } from '../../domain/memory-index';
import type { MemoryIndexFeed } from '../../ports/memory-index-feed';
import type { PartRegistry, StoredHolder } from '../../ports/part-registry';

/**
 * Marks changed contents in the feed and wakes the projector. The wake-up goes after the mark has committed, through
 * the outbox, so it is delivered at least once and the projector always finds the mark it was woken for. A wake-up
 * lost to a crash between the two is made up by the partition's next one or the projector's full pass.
 */
export class MemoryIndexMarks {
  constructor(
    private readonly feed: MemoryIndexFeed,
    private readonly outbox: Pick<OutboxRepository, 'append'>,
  ) {}

  async changed(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
  ): Promise<void> {
    for (const [partitionKey, keys] of changedContents(before, after)) {
      await this.feed.mark(orgId, partitionKey, keys);
      await this.outbox.append(memoryIndexWakeUp(orgId, partitionKey));
    }
  }

  /** A person's erasure: the partition is reconciled whole, and every point of it goes. */
  async erased(orgId: string, partitionKey: string): Promise<void> {
    await this.feed.reset(orgId, partitionKey);
    await this.outbox.append(memoryIndexWakeUp(orgId, partitionKey));
  }

  eraseOrg(orgId: string): Promise<number> {
    return this.feed.eraseOrg(orgId);
  }
}

/** A conversation's erasure of its holders that marks what it removed, so the projector removes their points. */
export const markedHolderRemoval = (
  registry: Pick<PartRegistry, 'holdersOfSession' | 'removeHolders'>,
  marks: Pick<MemoryIndexMarks, 'changed'>,
): Pick<PartRegistry, 'removeHolders'> => ({
  async removeHolders(orgId, sessionId, messageIds) {
    const before = await registry.holdersOfSession(orgId, sessionId);
    const removed = await registry.removeHolders(orgId, sessionId, messageIds);
    await marks.changed(
      orgId,
      before,
      await registry.holdersOfSession(orgId, sessionId),
    );
    return removed;
  },
});
