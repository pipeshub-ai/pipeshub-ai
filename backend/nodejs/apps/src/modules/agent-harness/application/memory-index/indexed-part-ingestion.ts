import type { PartRegistry } from '../../ports/part-registry';
import {
  PartIngestion,
  type PartSourceStore,
  type PartSyncOutcome,
  type PartSyncTarget,
} from '../memory-parts/part-ingestion';
import type { MemoryIndexMarks } from './memory-index-marks';

/**
 * `PartIngestion` that also tells the memory index what it changed: the holders of the synced conversations are read
 * before and after, and the contents whose holders differ are marked. Every registry write goes through a sync (a
 * change row, the hourly reconciliation, memory-off, a deleted conversation), so every one is marked.
 *
 * shortcut: a mark that fails after its sync wrote is retried with the sync, which then finds nothing changed, so the
 * content waits for the projector's full pass (daily by default); mark inside the registry's own unit if that shows up.
 */
export class IndexedPartIngestion extends PartIngestion {
  constructor(
    conversations: PartSourceStore,
    private readonly parts: PartRegistry,
    erasedAuthors: ConstructorParameters<typeof PartIngestion>[2],
    private readonly marks: MemoryIndexMarks,
  ) {
    super(conversations, parts, erasedAuthors);
  }

  override async syncMany(
    orgId: string,
    targets: readonly PartSyncTarget[],
  ): Promise<PartSyncOutcome[]> {
    const sessionIds = targets.map((t) => t.sessionId);
    const before = await this.parts.holdersOfSessions(orgId, sessionIds);
    const outcomes = await super.syncMany(orgId, targets);
    const after = await this.parts.holdersOfSessions(orgId, sessionIds);
    await this.marks.changed(orgId, before, after);
    return outcomes;
  }
}
