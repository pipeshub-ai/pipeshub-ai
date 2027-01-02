import { idOperator } from '../../id-filter-guard/mongo';
import type { QueryFilter } from 'mongoose';
import {
  MemoryCitation,
  citingLimit,
  CorrectionPrecondition,
  correctionPreconditionOf,
  definedOf,
  isCurrent,
  MemoryEntry,
  MemoryPrecondition,
  MemoryStatus,
  preconditionOf,
} from '../../../../modules/agent-harness/domain/memory';
import {
  CitingPage,
  MemoryChange,
  MemoryDeletePrecondition,
  MemoryEraser,
  MemoryFilter,
  MemoryStore,
  PendingRun,
  PendingRunsOptions,
  ReplacedMemory,
} from '../../../../modules/agent-harness/ports/memory-store';
import { isReplicaSet } from '../../../utils/replica-set';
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
  const { _id: _ignored, retiringSince: _moving, ...entry } = document;
  return structuredClone<MemoryEntry>(entry);
};

/** How long a correction moving a memory without a transaction may take before a read takes it for one that died. */
const REPAIR_AFTER_MS = 60_000;

export interface MongoMemoryStoreOptions {
  /** Whether MongoDB has multi-document transactions (a replica set); `REPLICA_SET_AVAILABLE` when not given. */
  transactions?: boolean;
  /** See `REPAIR_AFTER_MS`. */
  repairAfterMs?: number;
}

/** States `org_superseded_by`'s partial filter (a string): without it MongoDB does not use the index. */
const supersededBySome = (
  memoryIds: readonly string[],
): { $in: string[]; $type: 'string' } => ({
  $in: [...memoryIds],
  $type: 'string' as const,
});

/** `MemoryStore` over `agentMemories` (indexes: migrations `memories` and `memory-settlement`). */
export class MongoMemoryStore implements MemoryStore, MemoryEraser {
  private readonly transactions: boolean;
  private readonly repairAfterMs: number;

  constructor({ transactions, repairAfterMs }: MongoMemoryStoreOptions = {}) {
    this.transactions = transactions ?? isReplicaSet();
    this.repairAfterMs = repairAfterMs ?? REPAIR_AFTER_MS;
  }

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
    return stored === null ? null : ((await this.settled([stored]))[0] ?? null);
  }

  async byIds(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<MemoryEntry[]> {
    if (memoryIds.length === 0) return [];
    const stored = await AgentMemoryModel.find({
      _id: { $in: [...new Set(memoryIds)].map((id) => documentId(orgId, id)) },
    }).lean();
    return this.settled(stored);
  }

  async citing(
    orgId: string,
    recordId: string,
    page: CitingPage,
  ): Promise<MemoryEntry[]> {
    const limit = citingLimit(page.limit);
    if (limit === 0) return [];
    const stored = await AgentMemoryModel.find({
      orgId,
      citations: { $exists: true },
      'citations.recordId': recordId,
      ...(page.after !== undefined
        ? { memoryId: idOperator({ $gt: page.after }) }
        : {}),
    })
      .sort({ memoryId: 1 })
      .limit(limit)
      .lean();
    return stored.map((document) => entryOf(document as MemoryDocument));
  }

  async citationsByIds(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<MemoryCitation[]> {
    const wanted = new Set(citationIds);
    if (wanted.size === 0) return [];
    // Index `org_cited_citation` (migration `memory-citation-ids`): partial on `citations`, so the filter names it too.
    const stored = await AgentMemoryModel.find(
      {
        orgId,
        citations: { $exists: true },
        'citations.citationId': { $in: [...wanted] },
      },
      { citations: 1 },
    ).lean();
    const found = new Map<string, MemoryCitation>();
    for (const document of stored) {
      for (const citation of document.citations ?? []) {
        if (wanted.has(citation.citationId) && !found.has(citation.citationId))
          found.set(citation.citationId, structuredClone(citation));
      }
    }
    return [...found.values()];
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
    const all: QueryFilter<MemoryDocument>[] = [];
    if (filter.current === true) {
      // A move that died left its memory hidden and maybe still current: read it too, so `settled` finishes it.
      all.push({
        $or: [
          { supersededBy: null },
          { retiringSince: { $lte: Date.now() - this.repairAfterMs } },
        ],
      });
    }
    if (filter.fromNothing === true) {
      all.push({
        'label.complete': true,
        'label.sources': { $size: 0 },
        unnamedReads: false,
      });
    }
    if (filter.sessionOf !== undefined) {
      all.push({
        $or: [
          { scope: { $ne: 'session' } },
          ...(filter.sessionOf !== null
            ? [{ sessionId: filter.sessionOf }]
            : []),
        ],
      });
    }
    if (all.length > 0) query.$and = all;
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
    const entries = await this.settled(stored);
    // One settled as replaced took a place in the limit. Its move is finished, so the next read leaves it out.
    return filter.current === true && !entries.every(isCurrent)
      ? this.list(orgId, filter)
      : entries;
  }

  /**
   * The entries of `documents`, finishing first a move a correction began without a transaction and did not end
   * within `repairAfterMs` (it died between its writes, see `correctInSteps`): kept retired behind an accepted
   * correction, given back otherwise. One still in time is answered as stored, hidden behind its correction.
   */
  private async settled(documents: MemoryDocument[]): Promise<MemoryEntry[]> {
    const due = Date.now() - this.repairAfterMs;
    const entries = await Promise.all(
      documents.map(async (document) => {
        const since = document.retiringSince;
        if (since === undefined || since > due) {
          return entryOf(document);
        }
        const by = document.supersededBy ?? null;
        const correction =
          by === null
            ? null
            : await AgentMemoryModel.findById(documentId(document.orgId, by), {
                status: 1,
              }).lean();
        const finished = await AgentMemoryModel.findOneAndUpdate(
          { _id: document._id, supersededBy: by, retiringSince: since },
          correction?.status === 'accepted'
            ? { $unset: { retiringSince: 1 } }
            : { $set: { supersededBy: null }, $unset: { retiringSince: 1 } },
          { returnDocument: 'after' },
        ).lean();
        // Finished by another read, or changed since: read again.
        const now =
          finished ?? (await AgentMemoryModel.findById(document._id).lean());
        return now === null ? null : entryOf(now);
      }),
    );
    return entries.filter((entry): entry is MemoryEntry => entry !== null);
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
    // A correction replaced since it was read is history: it neither retires nor gives back what it replaced.
    const correction: QueryFilter<MemoryDocument> = {
      _id: documentId(orgId, memoryId),
      status,
      supersededBy: null,
      ...heldFilter(held),
    };
    if (!this.transactions) {
      return this.correctInSteps(memoryId, correction, change, {
        ...replaced,
        _id: documentId(orgId, replaced.memoryId),
      });
    }
    return inMongoTransaction(async (session) => {
      const _id = documentId(orgId, replaced.memoryId);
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

  /**
   * `updateCorrection` on a MongoDB without transactions (a standalone server): one conditional write per memory, in
   * an order no crash can turn into the correction accepted beside the memory it replaces. The replaced memory moves
   * first (retired, or marked to be given back), stamped `retiringSince`; then the correction, only while it is as
   * read; then the stamp goes. A correction write that loses puts the memory back. A crash in between leaves the
   * memory hidden behind its correction until a read finishes the move (`settled`); a delete of the correction gives
   * it back (`releaseOrErase`).
   */
  private async correctInSteps(
    memoryId: string,
    correction: QueryFilter<MemoryDocument>,
    change: MemoryChange,
    replaced: ReplacedMemory & { _id: string },
  ): Promise<MemoryEntry | 'replaced_changed' | null> {
    const { _id, retire } = replaced;
    if ((await AgentMemoryModel.exists(correction)) === null) return null;
    const since = Date.now();
    const moved = await AgentMemoryModel.updateOne(
      retire
        ? { _id, status: replaced.status ?? 'accepted', supersededBy: null }
        : { _id, supersededBy: memoryId },
      {
        $set: {
          ...(retire ? { supersededBy: memoryId } : {}),
          retiringSince: since,
        },
      },
    );
    const moves = moved.modifiedCount === 1;
    if (retire && !moves) {
      // Accepted already, or being accepted by another request, this correction is itself what replaced it: that is
      // the correction moving on.
      const mine = await AgentMemoryModel.exists({
        _id,
        supersededBy: memoryId,
      });
      return mine !== null ||
        (await AgentMemoryModel.exists(correction)) === null
        ? null
        : 'replaced_changed';
    }
    const stamped = { _id, supersededBy: memoryId, retiringSince: since };
    const updated = await AgentMemoryModel.findOneAndUpdate(
      correction,
      { $set: definedOf(change) },
      { returnDocument: 'after' },
    ).lean();
    if (updated === null) {
      if (moves) {
        await AgentMemoryModel.updateOne(stamped, {
          ...(retire ? { $set: { supersededBy: null } } : {}),
          $unset: { retiringSince: 1 },
        });
      }
      return null;
    }
    if (moves) {
      await AgentMemoryModel.updateOne(stamped, {
        $set: {
          supersededBy: retire ? memoryId : null,
          updatedAt: change.updatedAt,
        },
        $unset: { retiringSince: 1 },
      });
    }
    return entryOf(updated);
  }

  async delete(
    orgId: string,
    memoryId: string,
    { content, statuses }: MemoryDeletePrecondition = {},
  ): Promise<boolean> {
    const deleted = await AgentMemoryModel.findOneAndDelete(
      {
        _id: documentId(orgId, memoryId),
        ...(content !== undefined ? { content } : {}),
        ...(statuses !== undefined ? { status: { $in: [...statuses] } } : {}),
      },
      { projection: { memoryId: 1, status: 1 } },
    ).lean();
    if (deleted === null) return false;
    await this.releaseOrErase(orgId, [deleted]);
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
    await AgentMemoryTombstoneModel.deleteMany({
      orgId,
      // A string: the partial filter of the tombstones' session index.
      sessionId: idOperator({ $eq: sessionId, $type: 'string' as const }),
    });
    return this.eraseWithHistory(orgId, { orgId, sessionId });
  }

  async pendingRuns(
    before: number,
    limit: number,
    options: PendingRunsOptions = {},
  ): Promise<PendingRun[]> {
    const skipOrgs = [...(options.skipOrgs ?? [])].map(String);
    const skipOwners = (options.skipOwners ?? []).map((who) => ({
      orgId: who.orgId,
      ownerId: who.ownerId,
    }));
    const skipRuns = (options.skipRuns ?? []).map((run) => ({
      orgId: run.orgId,
      runId: run.runId,
    }));
    const runs = await AgentMemoryModel.aggregate<{
      _id: PendingRun;
    }>([
      {
        $match: {
          status: 'pending',
          createdAt: { $lt: before },
          runId: idOperator({ $ne: null }),
          ...(skipOrgs.length > 0
            ? { orgId: idOperator({ $nin: skipOrgs }) }
            : {}),
          ...(skipRuns.length + skipOwners.length > 0
            ? { $nor: [...skipRuns, ...skipOwners] }
            : {}),
        },
      },
      {
        $group: {
          _id: { orgId: '$orgId', runId: '$runId' },
          first: { $min: '$createdAt' },
        },
      },
      ...(options.perOrg !== undefined
        ? [
            // Each org's oldest `perOrg` runs, bounded as they are grouped (never the org's whole backlog).
            {
              $group: {
                _id: '$_id.orgId',
                runs: {
                  $topN: {
                    n: Math.max(options.perOrg, 1),
                    sortBy: { first: 1 as const, '_id.runId': 1 as const },
                    output: { _id: '$_id', first: '$first' },
                  },
                },
              },
            },
            { $unwind: '$runs' },
            { $replaceRoot: { newRoot: '$runs' } },
          ]
        : []),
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
    const found = (await AgentMemoryModel.find(query, {
      memoryId: 1,
      status: 1,
    }).lean()) as Array<Pick<MemoryDocument, 'memoryId' | 'status'>>;
    if (found.length === 0) return 0;
    const erased = (await AgentMemoryModel.deleteMany(query)).deletedCount;
    return erased + (await this.releaseOrErase(orgId, found));
  }

  /**
   * After deleting `deleted`: an accepted correction takes the memories it superseded with it (FIX-R2 C2). One that
   * was not accepted hid a memory only while it was being accepted without a transaction: that memory is given back.
   */
  private async releaseOrErase(
    orgId: string,
    deleted: ReadonlyArray<Pick<MemoryDocument, 'memoryId' | 'status'>>,
  ): Promise<number> {
    const kept = deleted.filter((d) => d.status === 'accepted');
    const waiting = deleted.filter((d) => d.status !== 'accepted');
    if (waiting.length > 0) {
      await AgentMemoryModel.updateMany(
        {
          orgId,
          supersededBy: supersededBySome(waiting.map((d) => d.memoryId)),
        },
        { $set: { supersededBy: null }, $unset: { retiringSince: 1 } },
      );
    }
    return kept.length === 0
      ? 0
      : this.eraseSuperseded(
          orgId,
          kept.map((d) => d.memoryId),
        );
  }

  private async eraseSuperseded(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<number> {
    let count = 0;
    let gone = [...memoryIds];
    while (gone.length > 0) {
      const query = { orgId, supersededBy: supersededBySome(gone) };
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
