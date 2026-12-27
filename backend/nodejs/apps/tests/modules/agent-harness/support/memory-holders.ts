import { InMemoryMemoryStore } from '../../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import type { MemoryHolderAccess } from '../../../../src/modules/agent-harness/application/shared-citations';
import type { MemoryEntry } from '../../../../src/modules/agent-harness/domain/memory';
import type { TurnLabel } from '../../../../src/modules/agent-harness/domain/turn-labels';

/**
 * Kept memories and who may open which conversation, for the reader check of answers' memory holders (ADR-MEM-06 E4).
 * A conversation's audience here is only who `opens` it; `failing` makes every read throw.
 */
export class MemoryHolderFixture {
  readonly memories = new InMemoryMemoryStore();
  readonly sessionReads: Array<{ actorId: string; sessionId: string }> = [];
  failing = false;
  private readonly readers = new Set<string>();

  readonly access: MemoryHolderAccess = {
    memories: {
      byIds: (orgId, memoryIds) => {
        if (this.failing) return Promise.reject(new RangeError('memory store down'));
        return this.memories.byIds(orgId, memoryIds);
      },
    },
    sessions: {
      findStreamAccess: (scope) => {
        if (this.failing) return Promise.reject(new RangeError('session store down'));
        this.sessionReads.push({ actorId: scope.actorId, sessionId: scope.sessionId });
        return Promise.resolve(this.readers.has(`${scope.sessionId}/${scope.actorId}`) ? { audience: 'shared' } : null);
      },
    },
  };

  opens(userId: string, sessionId: string): this {
    this.readers.add(`${sessionId}/${userId}`);
    return this;
  }

  /** A kept memory of `ownerId`'s, learned in `sessionId` (null: in no conversation). */
  async keep(
    orgId: string,
    memoryId: string,
    ownerId: string,
    sessionId: string | null,
    label: TurnLabel = { complete: true, sources: [] },
    said: { unnamedReads?: boolean } = { unnamedReads: false },
  ): Promise<void> {
    const entry: MemoryEntry = {
      memoryId,
      orgId,
      scope: 'user',
      ownerId,
      agentKey: null,
      sessionId,
      runId: null,
      origin: 'model',
      kind: 'fact',
      content: 'a kept fact',
      status: 'accepted',
      label,
      createdAt: 1,
      updatedAt: 1,
      reviewedBy: null,
      reviewedAt: null,
      ...said,
    };
    await this.memories.propose(entry);
  }

  async erase(orgId: string, memoryId: string): Promise<void> {
    await this.memories.delete(orgId, memoryId);
  }
}
