import { idOperator } from '../../id-filter-guard/mongo';
import type { QueryFilter } from 'mongoose';
import {
  CorrectionPrecondition,
  correctionPreconditionOf,
  definedOf,
  MemoryEntry,
  MemoryPrecondition,
  MemoryStatus,
  preconditionOf,
} from '../../../../modules/agent-harness/domain/memory';
import {
  MemoryChange,
  MemoryDeletePrecondition,
  MemoryEraser,
  MemoryFilter,
  MemoryStore,
  PendingRun,
  ReplacedMemory,
} from '../../../../modules/agent-harness/ports/memory-store';
import { inMongoTransaction } from '../durable-transaction/mongo';
import { AgentMemoryModel, MemoryDocument } from './schema/memory.schema';
import { AgentMemoryTombstoneModel } from './schema/memory-tombstone.schema';
import type { MemoryTombstone } from '../../../../modules/agent-harness/domain/memory-tombstones';

const documentId = (orgId: string, memoryId: string): string =>
  `${orgId}:${memoryId}`;

const DUPLICATE_KEY = 11000;

/** The filter for a `held` precondition: absent, any review state. */
const heldFilter = (
  held: MemoryPrecondition['held'],
): QueryFilter<MemoryDocument> =>
  held === undefined
    ? {}
    : held === null
      ? { settleReason: null }
      : { settleReason: 'target_changed', currentHead: held.currentHead };

const entryOf = (document: MemoryDocument): MemoryEntry => {
  const { _id: _ignored, ...entry } = document;
  return structuredClone<MemoryEntry>(entry);
};

/** `MemoryStore` over `agentMemories` (indexes: migrations `memories` and `memory-settlement`). */
export class MongoMemoryStore implements MemoryStore, MemoryEraser {
  async propose(
    entry: MemoryEntry,
  ): Promise<{ memory: MemoryEntry; created: boolean }> {
    const _id = documentId(entry.orgId, entry.memoryId);
    try {
      await AgentMemoryModel.create([{ ...entry, _id }]);
      return { memory: structuredClone(entry), created: true };
    } catch (error) {
      if ((error as { code?: unknown }).code !== DUPLICATE_KEY) throw error;
    }
    const stored = await AgentMemoryModel.findById(_id).lean();
    if (stored === null) {
      throw new Error('memory vanished between insert and read');
    }
    return { memory: entryOf(stored), created: false };
  }

  async get(orgId: string, memoryId: string): Promise<MemoryEntry | null> {
    const stored = await AgentMemoryModel.findById(
      documentId(orgId, memoryId),
    ).lean();
    return stored === null ? null : entryOf(stored);
  }

  async byIds(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<MemoryEntry[]> {
    if (memoryIds.length === 0) return [];
    const stored = await AgentMemoryModel.find({
      _id: { $in: [...new Set(memoryIds)].map((id) => documentId(orgId, id)) },
    }).lean();
    return stored.map((document) => entryOf(document as MemoryDocument));
  }

  async list(orgId: string, filter: MemoryFilter): Promise<MemoryEntry[]> {
    const query: QueryFilter<MemoryDocument> = { orgId };
    if (filter.ownerId !== undefined) query.ownerId = filter.ownerId;
    if (filter.agentKey !== undefined) query.agentKey = filter.agentKey;
    if (filter.runId !== undefined) query.runId = filter.runId;
    if (filter.scopes !== undefined) query.scope = { $in: [...filter.scopes] };
    if (filter.statuses !== undefined) {
      query.status = { $in: [...filter.statuses] };
    }
    if (filter.after !== undefined) {
      query.$or = [
        { createdAt: { $lt: filter.after.createdAt } },
        {
          createdAt: filter.after.createdAt,
          memoryId: idOperator({ $gt: filter.after.memoryId }),
        },
      ];
    }
    const stored = await AgentMemoryModel.find(query)
      .sort({ createdAt: -1, memoryId: 1 })
      .limit(filter.limit)
      .lean();
    return stored.map((document) => entryOf(document as MemoryDocument));
  }

  async update(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected?: MemoryEntry['status'] | MemoryPrecondition,
  ): Promise<MemoryEntry | null> {
    const { status, current, held } = preconditionOf(expected);
    const updated = await AgentMemoryModel.findOneAndUpdate(
      {
        _id: documentId(orgId, memoryId),
        ...(status !== undefined ? { status } : {}),
        ...(current === true ? { supersededBy: null } : {}),
        ...heldFilter(held),
      },
      { $set: definedOf(change) },
      { returnDocument: 'after' },
    ).lean();
    return updated === null ? null : entryOf(updated);
  }

  updateCorrection(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected: MemoryStatus | CorrectionPrecondition,
    replaced: ReplacedMemory,
  ): Promise<MemoryEntry | 'replaced_changed' | null> {
    const { status, held } = correctionPreconditionOf(expected);
    return inMongoTransaction(async (session) => {
      const _id = documentId(orgId, replaced.memoryId);
      // A correction replaced since it was read is history: it neither retires nor gives back what it replaced.
      const correction = {
        _id: documentId(orgId, memoryId),
        status,
        supersededBy: null,
        ...heldFilter(held),
      };
      const old = await AgentMemoryModel.findOne(
        replaced.retire
          ? { _id, status: replaced.status ?? 'accepted', supersededBy: null }
          : { _id, supersededBy: memoryId },
        { _id: 1 },
        { session },
      ).lean();
      if (replaced.retire && old === null) {
        // Accepted already, this correction is itself what replaced it: that is the correction moving on.
        const waiting =
          await AgentMemoryModel.exists(correction).session(session);
        return waiting === null ? null : 'replaced_changed';
      }
      const updated = await AgentMemoryModel.findOneAndUpdate(
        correction,
        { $set: definedOf(change) },
        { returnDocument: 'after', session },
      ).lean();
      if (updated === null) return null;
      // Two corrections of one memory both read it as current: this write conflicts, so one of them runs again.
      if (old !== null) {
        await AgentMemoryModel.updateOne(
          { _id },
          {
            $set: {
              supersededBy: replaced.retire ? memoryId : null,
              updatedAt: change.updatedAt,
            },
          },
          { session },
        );
      }
      return entryOf(updated);
    });
  }

  async delete(
    orgId: string,
    memoryId: string,
    { content, statuses }: MemoryDeletePrecondition = {},
  ): Promise<boolean> {
    const result = await AgentMemoryModel.deleteOne({
      _id: documentId(orgId, memoryId),
      ...(content !== undefined ? { content } : {}),
      ...(statuses !== undefined ? { status: { $in: [...statuses] } } : {}),
    });
    if (result.deletedCount !== 1) return false;
    await this.eraseSuperseded(orgId, [memoryId]);
    return true;
  }

  async bury(tombstone: MemoryTombstone): Promise<void> {
    const { memoryIds, ...first } = tombstone;
    await AgentMemoryTombstoneModel.updateOne(
      { _id: documentId(tombstone.orgId, tombstone.tombstoneId) },
      { $setOnInsert: first, $addToSet: { memoryIds: { $each: memoryIds } } },
      { upsert: true },
    );
  }

  async buried(
    orgId: string,
    tombstoneIds: readonly string[],
  ): Promise<Set<string>> {
    if (tombstoneIds.length === 0) return new Set();
    const found = await AgentMemoryTombstoneModel.find(
      { _id: { $in: tombstoneIds.map((id) => documentId(orgId, id)) } },
      { tombstoneId: 1 },
    ).lean();
    return new Set(found.map((document) => document.tombstoneId));
  }

  async unbury(
    orgId: string,
    tombstoneId: string,
    keep?: { buriedBy: string },
  ): Promise<void> {
    await AgentMemoryTombstoneModel.deleteOne({
      _id: documentId(orgId, tombstoneId),
      // No element of memoryIds is that memory (an array of ids, not an id field the guard reads).
      ...(keep !== undefined ? { memoryIds: { $ne: keep.buriedBy } } : {}),
    });
  }

  async withdrawBury(
    orgId: string,
    tombstoneId: string,
    memoryId: string,
  ): Promise<void> {
    const _id = documentId(orgId, tombstoneId);
    await AgentMemoryTombstoneModel.updateOne(
      { _id },
      { $pull: { memoryIds: memoryId } },
    );
    // Checked in the delete: a bury landing in between adds its memory, and the tombstone stays.
    await AgentMemoryTombstoneModel.deleteOne({ _id, memoryIds: { $size: 0 } });
  }

  async eraseSession(orgId: string, sessionId: string): Promise<number> {
    await AgentMemoryTombstoneModel.deleteMany({ orgId, sessionId });
    return this.eraseWithHistory(orgId, { orgId, sessionId });
  }

  async pendingRuns(before: number, limit: number): Promise<PendingRun[]> {
    const runs = await AgentMemoryModel.aggregate<{
      _id: PendingRun;
    }>([
      {
        $match: {
          status: 'pending',
          createdAt: { $lt: before },
          runId: idOperator({ $ne: null }),
        },
      },
      {
        $group: {
          _id: { orgId: '$orgId', runId: '$runId' },
          first: { $min: '$createdAt' },
        },
      },
      { $sort: { first: 1, '_id.orgId': 1, '_id.runId': 1 } },
      { $limit: Math.max(limit, 1) },
    ]);
    return runs.map(({ _id }) => ({ orgId: _id.orgId, runId: _id.runId }));
  }

  async eraseUser(orgId: string, userId: string): Promise<number> {
    await AgentMemoryTombstoneModel.deleteMany({ orgId, ownerId: userId });
    return this.eraseWithHistory(orgId, { orgId, ownerId: userId });
  }

  async eraseOrg(orgId: string): Promise<number> {
    await AgentMemoryTombstoneModel.deleteMany({ orgId });
    return (await AgentMemoryModel.deleteMany({ orgId })).deletedCount;
  }

  /** Deletes what `query` matches and, transitively, what those memories superseded (FIX-R2 C2). */
  private async eraseWithHistory(
    orgId: string,
    query: QueryFilter<MemoryDocument>,
  ): Promise<number> {
    const ids = (
      await AgentMemoryModel.find(query, { memoryId: 1 }).lean()
    ).map((document) => (document as MemoryDocument).memoryId);
    if (ids.length === 0) return 0;
    const erased = (await AgentMemoryModel.deleteMany(query)).deletedCount;
    return erased + (await this.eraseSuperseded(orgId, ids));
  }

  private async eraseSuperseded(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<number> {
    let count = 0;
    let gone = [...memoryIds];
    while (gone.length > 0) {
      const query = { orgId, supersededBy: { $in: gone } };
      gone = (await AgentMemoryModel.find(query, { memoryId: 1 }).lean()).map(
        (document) => (document as MemoryDocument).memoryId,
      );
      if (gone.length === 0) break;
      count += (await AgentMemoryModel.deleteMany(query)).deletedCount;
    }
    return count;
  }

  async eraseAgent(orgId: string, agentKey: string): Promise<number> {
    return (
      await AgentMemoryModel.deleteMany({ orgId, scope: 'agent', agentKey })
    ).deletedCount;
  }
}
