import type { ClientSession } from 'mongoose';
import { MongoUnitOfWork, sessionOf } from '../../mongo';
import type { Tx } from '../../uow';
import { isReplicaSet } from '../../../utils/replica-set';
import type {
  FeedPage,
  MemoryIndexFeed,
} from '../../../../modules/agent-harness/ports/memory-index-feed';
import { pageAsOf } from '../../../../modules/agent-harness/domain/memory-index';
import { AgentMemoryIndexFeedModel } from './schema/memory-index-feed.schema';

const rowId = (orgId: string, partitionKey: string, contentKey = ''): string =>
  `${orgId}:${partitionKey}:${contentKey}`;

/**
 * `MemoryIndexFeed` over `agentMemoryIndexFeed`. On a replica set a mark is one transaction: the partition row's
 * increment is a write, so two marks of one partition conflict and one re-runs, and the sequence a reader sees covers
 * every content marked at it. A standalone server writes the increment, then the contents (see the port). Given the
 * transaction of a registry write, a mark is part of it.
 */
export class MongoMemoryIndexFeed implements MemoryIndexFeed<Tx> {
  private inUnit<T>(
    tx: Tx | undefined,
    fn: (s: ClientSession | undefined) => Promise<T>,
  ): Promise<T> {
    const session = sessionOf(tx);
    if (session !== undefined) return fn(session);
    return new MongoUnitOfWork(isReplicaSet()).run((t) => fn(sessionOf(t)));
  }

  private async bump(
    orgId: string,
    partitionKey: string,
    session: ClientSession | undefined,
    reset: boolean,
  ): Promise<number> {
    // One write moves the sequence and, for a reset, the floor with it: on a standalone server (no transaction) a reader
    // must never see the reset's sequence with the old floor, or it would read the erased partition as caught up.
    const next = { $add: [{ $ifNull: ['$seq', 0] }, 1] };
    const row = await AgentMemoryIndexFeedModel.findOneAndUpdate(
      { _id: rowId(orgId, partitionKey) },
      [
        {
          $set: {
            // Literals: an id that starts with `$` is stored, never read as a field path.
            orgId: { $literal: orgId },
            partitionKey: { $literal: partitionKey },
            contentKey: '',
            seq: next,
            floor: reset ? next : { $ifNull: ['$floor', 0] },
          },
        },
      ],
      { upsert: true, returnDocument: 'after', session, updatePipeline: true },
    ).lean();
    // An upsert answered 'after' always returns the row.
    return row.seq;
  }

  mark(
    orgId: string,
    partitionKey: string,
    contentKeys: readonly string[],
    tx?: Tx,
  ): Promise<number> {
    if (contentKeys.length === 0) return this.seq(orgId, partitionKey);
    return this.inUnit(tx, async (session) => {
      const seq = await this.bump(orgId, partitionKey, session, false);
      await AgentMemoryIndexFeedModel.bulkWrite(
        [...new Set(contentKeys)].map((contentKey) => ({
          updateOne: {
            filter: { _id: rowId(orgId, partitionKey, contentKey) },
            update: {
              $max: { seq },
              $setOnInsert: { orgId, partitionKey, contentKey },
            },
            upsert: true,
          },
        })),
        { session, ordered: false },
      );
      return seq;
    });
  }

  reset(orgId: string, partitionKey: string, tx?: Tx): Promise<number> {
    return this.inUnit(tx, async (session) => {
      const seq = await this.bump(orgId, partitionKey, session, true);
      await AgentMemoryIndexFeedModel.deleteMany(
        { orgId, partitionKey, contentKey: { $ne: '' } },
        { session },
      );
      return seq;
    });
  }

  async seq(orgId: string, partitionKey: string): Promise<number> {
    const row = await AgentMemoryIndexFeedModel.findById(
      rowId(orgId, partitionKey),
      { seq: 1 },
    ).lean();
    return row?.seq ?? 0;
  }

  since(
    orgId: string,
    partitionKey: string,
    after: number,
    limit: number,
  ): Promise<FeedPage | null> {
    return pageAsOf(
      after,
      limit,
      async () => {
        const head = await AgentMemoryIndexFeedModel.findById(
          rowId(orgId, partitionKey),
          { seq: 1, floor: 1 },
        ).lean();
        return { seq: head?.seq ?? 0, floor: head?.floor ?? 0 };
      },
      async (from, seq, max) => {
        const rows = await AgentMemoryIndexFeedModel.find(
          {
            orgId,
            partitionKey,
            seq: { $gt: from, $lte: seq },
            contentKey: { $ne: '' },
          },
          { contentKey: 1, _id: 0 },
        )
          .limit(max)
          .lean<Array<{ contentKey: string }>>();
        return rows.map((r) => r.contentKey);
      },
    );
  }

  async orgs(): Promise<string[]> {
    return (await AgentMemoryIndexFeedModel.distinct('orgId'))
      .map(String)
      .sort();
  }

  async eraseOrg(orgId: string): Promise<number> {
    const { deletedCount } = await AgentMemoryIndexFeedModel.deleteMany({
      orgId,
    });
    return deletedCount;
  }
}
