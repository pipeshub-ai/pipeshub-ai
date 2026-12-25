import type { OutboxRepository } from '../../../../libs/repositories/outbox/types';
import type { Tx } from '../../../../libs/repositories/uow';
import { changedContents, memoryIndexWakeUp } from '../../domain/memory-index';
import type { MemoryIndexFeed } from '../../ports/memory-index-feed';
import type { PartChangeMarks, StoredHolder } from '../../ports/part-registry';

/**
 * Marks changed contents in the feed and wakes the projector, in the unit of the registry write that changed them
 * (`tx`): the registry change, its mark and the wake-up's outbox row commit or roll back together, so the projector
 * always finds the mark it was woken for and a failed mark leaves the registry as it was for the retry to change again.
 */
export class MemoryIndexMarks implements PartChangeMarks<Tx> {
  constructor(
    private readonly feed: MemoryIndexFeed<Tx>,
    private readonly outbox: Pick<OutboxRepository, 'append'>,
  ) {}

  async changed(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
    tx?: Tx,
  ): Promise<void> {
    // In partition order: two PostgreSQL writes that mark the same partitions lock their rows in one order.
    const changed = [...changedContents(before, after)].sort(([a], [b]) =>
      a < b ? -1 : a > b ? 1 : 0,
    );
    for (const [partitionKey, keys] of changed) {
      await this.feed.mark(orgId, partitionKey, keys, tx);
      await this.outbox.append(memoryIndexWakeUp(orgId, partitionKey), tx);
    }
  }

  /** A person's erasure: the partition is reconciled whole, and every point of it goes. */
  async erased(orgId: string, partitionKey: string, tx?: Tx): Promise<void> {
    await this.feed.reset(orgId, partitionKey, tx);
    await this.outbox.append(memoryIndexWakeUp(orgId, partitionKey), tx);
  }

  eraseOrg(orgId: string): Promise<number> {
    return this.feed.eraseOrg(orgId);
  }
}
